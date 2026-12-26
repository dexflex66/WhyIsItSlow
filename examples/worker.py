"""Two simulated shutdown policies for a short, harmless background task."""
import subprocess
import sys
import time

if __name__ == "__main__":
    mode = sys.argv[1]
    if mode not in ("before", "after"):
        raise SystemExit("Choose before or after")
    helper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(1.8)"],
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL)
    time.sleep(.55)
    if mode == "after":
        helper.wait()
