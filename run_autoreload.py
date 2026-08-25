import os
import sys
import signal
import subprocess
from threading import Timer
from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler

class PyQtReloader(FileSystemEventHandler):
    def __init__(self, script_path):
        self.script_path = os.path.abspath(script_path)
        self.process = None
        self.debounce_timer = None
        self.start_count = 0
        self.start_app()

    def start_app(self):
        """Start or restart the PyQt application with proper cleanup"""
        try:
            # Terminate previous process if exists
            if self.process:
                print(f"\n🛑 Stopping previous process (PID: {self.process.pid})")
                self.process.terminate()
                try:
                    self.process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    print("⚠️ Process didn't terminate gracefully - forcing kill")
                    self.process.kill()
                    self.process.wait()

            # Start new process
            self.start_count += 1
            print(f"\n🚀 Starting application (Attempt #{self.start_count})")
            self.process = subprocess.Popen(
                [sys.executable, self.script_path],
                creationflags=(
                    subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" 
                    else 0
                )
            )
            print(f"✅ Process started (PID: {self.process.pid})")

        except Exception as e:
            print(f"🔥 Failed to start application: {str(e)}")

    def on_modified(self, event):
        """Handle file modification events with debouncing"""
        if not event.is_directory and event.src_path.endswith(".py"):
            file_name = os.path.basename(event.src_path)
            print(f"\n📁 Detected change in: {file_name}")
            
            # Cancel any pending restart
            if self.debounce_timer:
                self.debounce_timer.cancel()
            
            # Schedule new restart with debounce
            self.debounce_timer = Timer(1.0, self.start_app)  # 1 second debounce
            self.debounce_timer.start()
            print(f"⏳ Scheduled restart in 1 second...")

def cleanup(signum, frame):
    """Handle Ctrl+C gracefully"""
    print("\n🛑 Shutting down observer...")
    observer.stop()
    observer.join()
    sys.exit(0)

if __name__ == "__main__":
    # Set up signal handler for Ctrl+C
    signal.signal(signal.SIGINT, cleanup)
    
    # Validate script exists
    script_to_watch = "main.py"  # Change this to your script name
    if not os.path.exists(script_to_watch):
        print(f"❌ Error: Script '{script_to_watch}' not found!")
        sys.exit(1)

    print(f"🔍 Starting PyQt Auto-Reloader for '{script_to_watch}'")
    print("   Press Ctrl+C to stop\n" + "="*50)

    # Start the observer
    event_handler = PyQtReloader(script_to_watch)
    observer = Observer()
    observer.schedule(event_handler, path=".", recursive=True)
    observer.start()

    # Keep the main thread alive
    try:
        while observer.is_alive():
            observer.join(1)
    except KeyboardInterrupt:
        cleanup(None, None)