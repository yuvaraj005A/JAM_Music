"""
MusicJam Launcher — starts server in background then opens client GUI
Run: python launch.py
"""
import subprocess
import sys
import time
import os

def main():
    print("=" * 55)
    print("         🎵  MusicJam — Offline Spotify Jam")
    print("=" * 55)
    print()
    print("  HOW TO USE:")
    print("  ─────────────────────────────────────────────")
    print("  1. Run server.py on ONE machine:")
    print("       python server.py")
    print()
    print("  2. Run client.py on EACH machine (including the")
    print("     server machine):")
    print("       python client.py")
    print()
    print("  3. In the client, set the server's IP address,")
    print("     enter your name, and click Connect.")
    print()
    print("  4. Add songs via File → Add Songs… or Open Folder")
    print("     Double-click a song to add it to the queue.")
    print("     Press ▶ to play — everyone hears it together!")
    print()
    print("  REQUIREMENTS:")
    print("    pip install pygame   (for audio playback)")
    print()
    print("  Starting server + client on THIS machine…")
    print()

    # Start server in background
    server_proc = subprocess.Popen(
        [sys.executable, "server.py"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT
    )
    time.sleep(0.8)
    print(f"  Server PID: {server_proc.pid}  (listening on :8080)")
    print()

    # Start client in foreground
    try:
        subprocess.run([sys.executable, "client.py"])
    except KeyboardInterrupt:
        pass
    finally:
        server_proc.terminate()
        print("Server stopped.")

if __name__ == "__main__":
    main()
