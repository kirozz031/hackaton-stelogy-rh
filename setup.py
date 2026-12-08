import platform
import subprocess
import sys
import shutil
from pathlib import Path


def run_command(command):
    print(f"\n>>> {' '.join(command)}")
    subprocess.run(command, check=True)


def main():
    system = platform.system()

    print(f"Operating system detected: {system}")

    if sys.version_info[:2] != (3, 13):
        print("Python 3.13 is required.")
        sys.exit(1)

    if system == "Windows":
        python = [sys.executable]
        pip = [sys.executable, "-m", "pip"]

        venv_python = Path(".venv/Scripts/python.exe")

    elif system == "Linux":
        python = [sys.executable]
        pip = [sys.executable, "-m", "pip"]

        venv_python = Path(".venv/bin/python")

    else:
        print(f"Unsupported operating system: {system}")
        sys.exit(1)

    if not Path(".venv").exists():
        run_command(python + ["-m", "venv", ".venv"])
    else:
        print("Virtual environment already exists.")

    run_command([
        str(venv_python),
        "-m", "pip",
        "install", "-r", "requirements.txt"
    ])

    if not Path(".env").exists():
        shutil.copy(".env.example", ".env")
        print(".env file created.")
    else:
        print(".env already exists.")

    print("\nSetup completed successfully!")


if __name__ == "__main__":
    main()
