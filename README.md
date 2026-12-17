# GlowBridge
<img width="780" height="438" alt="image" src="https://github.com/user-attachments/assets/3003bc67-b718-4884-b1bf-0cff04f925ce" />


GlowBridge sends Spotify audio from an Apple Silicon Mac to a HomePod over AirPlay 2, with track artwork and metadata. In the tested setup, Sound Glow stayed active while the iPhone was locked and when Spotify was closed. The Mac must remain awake and connected to the network.

Direct iPhone Control Centre routing issue remains unresolved. The relay uses Spotify Connect and appears as a separate device in Spotify. Audio is converted to 44.1 kHz stereo 16-bit PCM. Volume syncing, latency and recovery after a HomePod restart need further testing.

## Requirements

- Apple Silicon Mac with macOS, Xcode Command Line Tools and Python 3
- HomePod and Mac on the same network
- Spotify Premium to generate a free Spotify Soloist key
- Spotify app on an iPhone, iPad or another device
- Permission for system audio capture

## Setup

1. Create a Python environment and install the pinned dependency.

   ```sh
   python3 -m venv .venv
   .venv/bin/pip install 'pyatv==0.18.0'
   ```

2. Download Spotify Soloist for Apple Silicon from [Spotify's official instructions](https://developer.spotify.com/personal/documentation/soloist/tutorials/getting-started). Extract it locally and generate your own Soloist key on the Spotify developer dashboard. Keep the key and Soloist state private.

3. Store the key using Soloist's interactive setup command. Replace the path with the executable you downloaded.

   ```sh
   /path/to/soloist setup-api-key --data-dir "$HOME/GlowBridge/soloist-state"
   ```

4. Build the audio capture app in a local directory.

   ```sh
   mkdir -p "$HOME/GlowBridge/build"
   ./mac-relay/build-tap "$HOME/GlowBridge/build"
   ```

5. Run the relay. Set `--name` to your HomePod's name. The system may ask you to allow system audio recording.

   ```sh
   export GLOWBRIDGE_SOLOIST="/path/to/soloist"
   export GLOWBRIDGE_SOLOIST_STATE="$HOME/GlowBridge/soloist-state"
   export GLOWBRIDGE_TAP="$HOME/GlowBridge/build/GlowBridge Capture.app/Contents/MacOS/GlowTap"
   export GLOWBRIDGE_PYTHON="$PWD/.venv/bin/python"
   ./mac-relay/start-mac-relay --name "HomePod"
   ```

6. In Spotify's device list, select **GlowBridge** and play a track. Adjust the HomePod's volume in the Home app or on the speaker. Press Control-C in Terminal to stop.

## Diagnostics

Run `./glowbridge --name "HomePod" --once` with `GLOWBRIDGE_PYTHON` pointing to the environment above. Add `--output capture.jsonl` for a local recording. Logs can contain playback information. Review them before sharing.

## Remove

Stop the relay and delete the cloned repository, the local Soloist files and its state directory. Remove the audio recording permission in macOS Privacy & Security if desired.

## Other Notes

README.md generated with help of AI. Not yet tested on Homepod Mini 2 and the Spotify app, but would love to know if it works. :)
