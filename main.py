import subprocess
import sys
import time

SCRIPTS = ["desco_bot.py", "cineplex_bot.py"]


def main():
    procs = {s: subprocess.Popen([sys.executable, s]) for s in SCRIPTS}
    print("Started:", ", ".join(SCRIPTS), flush=True)

    try:
        while True:
            for script, proc in list(procs.items()):
                code = proc.poll()
                if code is not None:
                    print(f"[main] {script} exited with code {code}. Restarting in 5s...", flush=True)
                    time.sleep(5)
                    procs[script] = subprocess.Popen([sys.executable, script])
            time.sleep(3)
    except KeyboardInterrupt:
        for proc in procs.values():
            proc.terminate()


if __name__ == "__main__":
    main()