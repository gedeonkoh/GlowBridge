#import <Foundation/Foundation.h>
#import <CoreAudio/CoreAudio.h>
#import <CoreAudio/CATapDescription.h>
#import <CoreAudio/AudioHardwareTapping.h>
#import <AVFoundation/AVFoundation.h>
#include <stdatomic.h>
#include <signal.h>
#include <errno.h>
#include <fcntl.h>
#include <unistd.h>

static volatile sig_atomic_t stopping;
static void stopCapture(int signalNumber) { stopping = 1; }

static OSStatus readProperty(AudioObjectID object, AudioObjectPropertySelector selector,
                             UInt32 qualifierSize, const void *qualifier,
                             UInt32 size, void *result) {
    AudioObjectPropertyAddress address = {
        selector, kAudioObjectPropertyScopeGlobal, kAudioObjectPropertyElementMain
    };
    return AudioObjectGetPropertyData(object, &address, qualifierSize, qualifier, &size, result);
}

static void report(const char *operation, OSStatus status) {
    fprintf(stderr, "GlowTap: %s (%d)\n", operation, (int)status);
}

static int capture(pid_t pid, BOOL muteSource) {
    AudioObjectID process = kAudioObjectUnknown;
    OSStatus status = readProperty(kAudioObjectSystemObject, kAudioHardwarePropertyTranslatePIDToProcessObject,
                                   sizeof(pid), &pid, sizeof(process), &process);
    if (status || process == kAudioObjectUnknown) {
        report("source process has no Core Audio object", status);
        return 1;
    }
    CATapDescription *description = [[CATapDescription alloc] initStereoMixdownOfProcesses:@[@(process)]];
    description.name = @"GlowBridge Spotify capture";
    description.privateTap = YES;
    description.muteBehavior = muteSource ? CATapMutedWhenTapped : CATapUnmuted;
    AudioObjectID tap = kAudioObjectUnknown;
    status = AudioHardwareCreateProcessTap(description, &tap);
    if (status) {
        report("cannot create process tap", status);
        return 1;
    }

    AudioObjectID aggregate = kAudioObjectUnknown;
    AudioDeviceIOProcID callback = NULL;
    BOOL started = NO;
    int result = 1;
    @try {
        AudioStreamBasicDescription stream = {0};
        status = readProperty(tap, kAudioTapPropertyFormat, 0, NULL, sizeof(stream), &stream);
        if (status || stream.mSampleRate <= 0 || stream.mBytesPerFrame == 0) {
            report("cannot read input PCM format", status);
            return 1;
        }
        AVAudioFormat *inputFormat = [[AVAudioFormat alloc] initWithStreamDescription:&stream];
        AVAudioFormat *outputFormat = [[AVAudioFormat alloc] initWithCommonFormat:AVAudioPCMFormatInt16
                                                                       sampleRate:44100
                                                                         channels:2 interleaved:YES];
        AVAudioConverter *converter = [[AVAudioConverter alloc] initFromFormat:inputFormat toFormat:outputFormat];
        AVAudioPCMBuffer *input = [[AVAudioPCMBuffer alloc] initWithPCMFormat:inputFormat frameCapacity:8192];
        AVAudioFrameCount outputCapacity = (AVAudioFrameCount)(8192 * 44100 / stream.mSampleRate) + 256;
        AVAudioPCMBuffer *output = [[AVAudioPCMBuffer alloc] initWithPCMFormat:outputFormat
                                                                frameCapacity:outputCapacity];
        if (!converter || !input || !output) {
            report("unsupported Core Audio input format", 0);
            return 1;
        }

        NSDictionary *options = @{
            @kAudioAggregateDeviceNameKey: @"GlowBridge private input",
            @kAudioAggregateDeviceUIDKey: NSUUID.UUID.UUIDString,
            @kAudioAggregateDeviceIsPrivateKey: @YES,
            @kAudioAggregateDeviceTapAutoStartKey: @YES,
            @kAudioAggregateDeviceTapListKey: @[@{
                @kAudioSubTapUIDKey: description.UUID.UUIDString,
                @kAudioSubTapDriftCompensationKey: @YES,
            }],
        };
        status = AudioHardwareCreateAggregateDevice((__bridge CFDictionaryRef)options, &aggregate);
        if (status) {
            report("cannot create private aggregate device", status);
            return 1;
        }

        if (isatty(STDOUT_FILENO) || fcntl(STDOUT_FILENO, F_SETFL, O_NONBLOCK) < 0) {
            fprintf(stderr, "GlowTap: connect stdout to a PCM consumer\n");
            return 1;
        }
        __block atomic_bool outputFailed = false;
        __block atomic_uint dropped = 0;
        dispatch_queue_t queue = dispatch_queue_create("local.glowbridge.audio", DISPATCH_QUEUE_SERIAL);
        status = AudioDeviceCreateIOProcIDWithBlock(&callback, aggregate, queue,
            ^(const AudioTimeStamp *now, const AudioBufferList *captured, const AudioTimeStamp *inputTime,
              AudioBufferList *unused, const AudioTimeStamp *outputTime) {
                if (!captured || captured->mNumberBuffers == 0 || atomic_load(&outputFailed)) return;
                const UInt32 frames = captured->mBuffers[0].mDataByteSize / stream.mBytesPerFrame;
                if (frames == 0) return;
                AudioBufferList *target = input.mutableAudioBufferList;
                if (frames > input.frameCapacity || captured->mNumberBuffers != target->mNumberBuffers) {
                    atomic_fetch_add(&dropped, 1);
                    return;
                }
                input.frameLength = frames;
                for (UInt32 index = 0; index < target->mNumberBuffers; index++) {
                    const UInt32 size = target->mBuffers[index].mDataByteSize;
                    if (!captured->mBuffers[index].mData || captured->mBuffers[index].mDataByteSize < size) {
                        atomic_fetch_add(&dropped, 1);
                        return;
                    }
                    memcpy(target->mBuffers[index].mData, captured->mBuffers[index].mData, size);
                }
                __block BOOL supplied = NO;
                output.frameLength = 0;
                AVAudioConverterOutputStatus conversion = [converter convertToBuffer:output
                    error:nil withInputFromBlock:^AVAudioBuffer *(AVAudioPacketCount requested,
                                                                  AVAudioConverterInputStatus *inputStatus) {
                        *inputStatus = supplied ? AVAudioConverterInputStatus_NoDataNow : AVAudioConverterInputStatus_HaveData;
                        if (supplied) return nil;
                        supplied = YES;
                        return input;
                    }];
                if (conversion == AVAudioConverterOutputStatus_Error) {
                    atomic_store(&outputFailed, true);
                    return;
                }
                const AudioBuffer data = output.audioBufferList->mBuffers[0];
                const uint8_t *bytes = data.mData;
                for (UInt32 offset = 0; offset < data.mDataByteSize;) {
                    UInt32 chunk = MIN(512, data.mDataByteSize - offset);
                    ssize_t count = write(STDOUT_FILENO, bytes + offset, chunk);
                    if (count == 0 || (count < 0 && errno != EAGAIN && errno != EINTR)) {
                        atomic_store(&outputFailed, true);
                        return;
                    }
                    if (count < 0) {
                        atomic_fetch_add(&dropped, 1);
                        return;
                    }
                    offset += (UInt32)count;
                }
            });
        if (status || !callback) {
            report("cannot create audio IO procedure", status);
            return 1;
        }
        status = AudioDeviceStart(aggregate, callback);
        if (status) {
            report("cannot start capture. Check System Audio Recording permission", status);
            return 1;
        }
        started = YES;
        fprintf(stderr, "GlowTap: source PID %d, 44100 Hz stereo s16le\n", pid);
        while (!stopping && !atomic_load(&outputFailed) && kill(pid, 0) == 0) {
            usleep(200000);
            unsigned int lost = atomic_exchange(&dropped, 0);
            if (lost) fprintf(stderr, "GlowTap: %u buffers dropped\n", lost);
        }
        result = stopping ? 0 : 1;
    } @finally {
        if (started) AudioDeviceStop(aggregate, callback);
        if (callback) AudioDeviceDestroyIOProcID(aggregate, callback);
        if (aggregate != kAudioObjectUnknown) AudioHardwareDestroyAggregateDevice(aggregate);
        AudioHardwareDestroyProcessTap(tap);
    }
    return result;
}

int main(int argc, char **argv) {
    @autoreleasepool {
        if (argc == 2 && strcmp(argv[1], "--help") == 0) {
            puts("GlowTap PID [--mute-source]: send stereo 44.1 kHz signed 16-bit PCM to stdout");
            return 0;
        }
        char *end = NULL;
        long pid = argc > 1 ? strtol(argv[1], &end, 10) : 0;
        BOOL mute = argc == 3 && strcmp(argv[2], "--mute-source") == 0;
        if (pid < 2 || pid > INT_MAX || !end || *end || argc > 3 || (argc == 3 && !mute) || isatty(STDOUT_FILENO)) {
            fprintf(stderr, "Usage: GlowTap PID [--mute-source] | PCM-consumer\n");
            return 2;
        }
        signal(SIGINT, stopCapture);
        signal(SIGTERM, stopCapture);
        signal(SIGPIPE, SIG_IGN);
        return capture((pid_t)pid, mute);
    }
}
