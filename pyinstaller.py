import os
import sys
import subprocess


def build_exe():
    print("🚀 Starting PyInstaller build for Windows System EQ...\n")

    # Detect if ui folder exists
    if not os.path.exists("ui"):
        print("⚠️  'ui' folder not found! Make sure it is in the same directory.")
        input("Press Enter to continue anyway...")

    cmd = [
        "pyinstaller",
        "--onefile",           # Single executable
        "--noconsole",         # No console window (GUI only)
        "--add-data", "ui;ui",  # Include the ui folder
        "--hidden-import", "sounddevice",
        "--hidden-import", "websockets",
        "--hidden-import", "keyboard",
        "--hidden-import", "scipy.signal",
        "--hidden-import", "scipy",
        "--hidden-import", "numpy",
        "--clean",             # Clean previous build cache
        # "--icon=icon.ico",   # Uncomment and add your .ico file if you have one
        "eq_windows.py"
    ]

    try:
        print("Building... This may take 1-2 minutes.\n")
        result = subprocess.run(
            cmd, capture_output=True, text=True, shell=True)

        if result.returncode == 0:
            print("✅ Build completed successfully!")
            print(
                f"📁 Executable should be in: {os.path.join('dist', 'eq_windows.exe')}")
        else:
            print("❌ Build failed!")
            print(result.stderr)

    except FileNotFoundError:
        print("❌ PyInstaller not found!")
        print("   Please install it first:")
        print("   pip install pyinstaller")
    except Exception as e:
        print(f"Error: {e}")


if __name__ == "__main__":
    # Optional: Auto install missing packages
    required = ["pyinstaller", "sounddevice",
                "numpy", "scipy", "websockets", "keyboard"]
    for pkg in required:
        try:
            __import__(pkg)
        except ImportError:
            print(f"Installing missing package: {pkg}")
            subprocess.check_call(
                [sys.executable, "-m", "pip", "install", pkg])

    build_exe()
    input("\nPress Enter to exit...")
