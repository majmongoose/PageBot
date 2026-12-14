#!/usr/bin/python3
import asyncio
import discord
import os
import subprocess
import time
import secrets_file
import threading
from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler
import shutil
import tempfile
import speech_recognition as sr

def wait_for_file_ready(filepath, stable_seconds=1, timeout=60):
    elapsed = 0
    last_size = -1
    stable_time = 0
    while elapsed < timeout:
        try:
            size = os.path.getsize(filepath)
        except OSError:
            return False
        if size == last_size:
            stable_time += 1
            if stable_time >= stable_seconds:
                return True
        else:
            stable_time = 0
        last_size = size
        time.sleep(1)
        elapsed += 1
    return False

last_file_time = time.time()
_processing_lock = threading.Lock()
_processing_files = set()
_debounce_timers = {}
_debounce_lock = threading.Lock()

DEBOUNCE_SECONDS = 0.5
AMR_MAX_AGE_SECONDS = 600
AMR_SWEEP_INTERVAL = 120
STUCK_FFMPEG_SECONDS = 60
STUCK_FFMPEG_CHECK_INTERVAL = 20

_completed_files = set()

def remove_when_released(path, retry_seconds=2, give_up_after=300):
    deadline = time.time() + give_up_after
    while True:
        try:
            os.remove(path)
            return
        except FileNotFoundError:
            return
        except OSError:
            if time.time() >= deadline:
                print(f"[MP3] Gave up deleting (still in use): {path}")
                return
            time.sleep(retry_seconds)

def mark_file_activity():
    global last_file_time
    last_file_time = time.time()

def delete_amr_files(max_age_seconds):
    now = time.time()
    for name in os.listdir(secrets_file.watch_folder):
        if not name.lower().endswith('.amr'):
            continue
        path = os.path.join(secrets_file.watch_folder, name)
        try:
            if now - os.path.getmtime(path) >= max_age_seconds:
                os.remove(path)
                print(f"[AMR] Removed: {path}")
        except OSError:
            pass

def sweep_amr_files():
    while True:
        time.sleep(AMR_SWEEP_INTERVAL)
        try:
            delete_amr_files(AMR_MAX_AGE_SECONDS)
        except Exception as e:
            print(f"[ERROR] AMR sweep: {e}")

_FIND_FFMPEG_PS = (
    "Get-CimInstance Win32_Process -Filter \"Name='ffmpeg.exe'\" | "
    "ForEach-Object { '{0}|{1}|{2}|{3}' -f $_.ProcessId, $_.ParentProcessId, "
    "[int]((Get-Date) - $_.CreationDate).TotalSeconds, $_.CommandLine }"
)

def kill_stuck_ffmpeg():
    my_pid = os.getpid()
    while True:
        time.sleep(STUCK_FFMPEG_CHECK_INTERVAL)
        try:
            result = subprocess.run(
                ['powershell', '-NoProfile', '-Command', _FIND_FFMPEG_PS],
                capture_output=True, text=True, timeout=30,
                creationflags=subprocess.CREATE_NO_WINDOW)
            for line in result.stdout.splitlines():
                parts = line.split('|', 3)
                if len(parts) != 4 or not parts[0].isdigit():
                    continue
                pid, parent_pid, age, cmdline = int(parts[0]), int(parts[1]), int(parts[2]), parts[3]
                if parent_pid == my_pid or '.wav' not in cmdline.lower():
                    continue
                if age >= STUCK_FFMPEG_SECONDS:
                    subprocess.run(['taskkill', '/F', '/PID', str(pid)],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    print(f"[FFMPEG] Killed stuck TTD ffmpeg (pid {pid}, {age}s old): {cmdline}")
        except Exception as e:
            print(f"[ERROR] Stuck ffmpeg check: {e}")

def _process_file(filepath):
    global last_file_time
    with _debounce_lock:
        _debounce_timers.pop(filepath, None)
    filename, file_extension = os.path.splitext(filepath)
    last_file_time = time.time()
    try:
        if file_extension.lower() == '.mp3':
            with _processing_lock:
                if filepath in _processing_files:
                    print(f"[SKIP] Already processing: {filepath}")
                    return
                if filepath in _completed_files:
                    print(f"[SKIP] Already uploaded: {filepath}")
                    return
                _processing_files.add(filepath)
            try:
                print(f"[MP3] Processing: {filepath}")
                if not wait_for_file_ready(filepath):
                    if not os.path.exists(filepath):
                        print(f"[MP3] File disappeared, skipping: {filepath}")
                        return
                    print(f"[MP3] File still changing after timeout, converting anyway: {filepath}")
                if secrets_file.speech_to_text:
                    mp3_copy = os.path.join(tempfile.gettempdir(), os.path.basename(filename) + '_stt.mp3')
                    shutil.copy2(filepath, mp3_copy)
                print(f"[MP3] Converting to MP4: {filepath}")
                mp4_file = convert_to_mp4(filepath)
                if mp4_file is None:
                    print(f"[MP3] Conversion failed: {filepath}")
                    if secrets_file.speech_to_text:
                        remove_when_released(mp3_copy, give_up_after=0)
                    return
                print(f"[MP3] Uploading to Discord: {mp4_file}")
                submit_to_discord(upload_to_discord(mp4_file), f"upload {mp4_file}")
                with _processing_lock:
                    _completed_files.add(filepath)
                threading.Thread(target=remove_when_released, args=(filepath,), daemon=True).start()
                if secrets_file.speech_to_text:
                    print(f"[STT] Transcribing in background: {filepath}")
                    mp4_basename = os.path.basename(mp4_file)
                    def do_transcribe():
                        text = convert_to_text(mp3_copy)
                        try:
                            os.remove(mp3_copy)
                        except OSError:
                            pass
                        if text:
                            submit_to_discord(send_transcript(mp4_basename, text), f"transcript {mp4_basename}")
                    threading.Thread(target=do_transcribe, daemon=True).start()
            finally:
                with _processing_lock:
                    _processing_files.discard(filepath)
    except Exception as e:
        print(f"[ERROR] Processing {filepath}: {e}")

class MyHandler(FileSystemEventHandler):
    def on_created(self, event):
        if event.is_directory:
            return
        filepath = event.src_path
        filename, file_extension = os.path.splitext(filepath)
        ext = file_extension.lower()
        print(f"[EVENT] on_created: {filepath}")
        if filename.endswith('_stt'):
            print(f"[EVENT] Ignoring _stt file: {filepath}")
            return
        if ext == '.amr':
            mark_file_activity()
            return
        if ext != '.mp3':
            print(f"[EVENT] Ignoring non-target file: {filepath}")
            return
        with _debounce_lock:
            if filepath in _debounce_timers:
                _debounce_timers[filepath].cancel()
                print(f"[DEBOUNCE] Reset timer: {filepath}")
            timer = threading.Timer(DEBOUNCE_SECONDS, _process_file, args=(filepath,))
            _debounce_timers[filepath] = timer
            timer.start()
            print(f"[DEBOUNCE] Started timer ({DEBOUNCE_SECONDS}s): {filepath}")

    def on_modified(self, event):
        if event.is_directory:
            return
        filepath = event.src_path
        filename, file_extension = os.path.splitext(filepath)
        ext = file_extension.lower()
        print(f"[EVENT] on_modified: {filepath}")
        if filename.endswith('_stt') or ext != '.mp3':
            return
        with _debounce_lock:
            if filepath in _debounce_timers:
                _debounce_timers[filepath].cancel()
                print(f"[DEBOUNCE] Reset timer (modified): {filepath}")
            timer = threading.Timer(DEBOUNCE_SECONDS, _process_file, args=(filepath,))
            _debounce_timers[filepath] = timer
            timer.start()

FFMPEG_TIMEOUT = 120

def submit_to_discord(coro, description):
    future = asyncio.run_coroutine_threadsafe(coro, client.loop)
    def report(f):
        exc = f.exception()
        if exc:
            print(f"[ERROR] Discord {description} failed: {exc!r}")
    future.add_done_callback(report)

def convert_to_mp4(mp3_file):
    try:
        mp4_file = os.path.splitext(mp3_file)[0] + '.mp4'
        result = subprocess.run([
            'ffmpeg', '-y', '-loop', '1',
            '-i', secrets_file.image_path,
            '-i', mp3_file,
            '-c:a', 'aac', '-b:a', '192k',
            '-c:v', 'libx264', '-preset', 'ultrafast', '-tune', 'stillimage', '-pix_fmt', 'yuv420p',
            '-shortest', mp4_file
        ], stdin=subprocess.DEVNULL, timeout=FFMPEG_TIMEOUT)
        if result.returncode != 0:
            print(f"[ERROR] ffmpeg exited with code {result.returncode} for {mp3_file}")
            return None
        return mp4_file
    except subprocess.TimeoutExpired:
        print(f"[ERROR] ffmpeg timed out after {FFMPEG_TIMEOUT}s for {mp3_file}")
        return None
    except Exception as e:
        print(f"Error during conversion: {e}")
        return None

def convert_to_text(mp3_path):
    wav_file = os.path.splitext(mp3_path)[0] + '.wav'
    try:
        subprocess.run(['ffmpeg', '-y', '-i', mp3_path, wav_file],
                       stdin=subprocess.DEVNULL, timeout=FFMPEG_TIMEOUT)
        r = sr.Recognizer()
        with sr.AudioFile(wav_file) as source:
            data = r.record(source)
        text = r.recognize_google(data)
        return text
    except sr.UnknownValueError:
        print(f"[STT] No speech recognized: {mp3_path}")
        return ""
    except Exception as e:
        print(f"Error during conversion: {e}")
        return ""
    finally:
        try:
            os.remove(wav_file)
        except OSError:
            pass

def parse_dispatch_filename(filename):
    name = os.path.splitext(filename)[0]
    parts = name.split('-', 1)
    station_number = parts[0].strip()
    remainder = parts[1].strip() if len(parts) > 1 else ""
    segments = remainder.split('_')
    station_name = segments[0] if segments else ""
    timestamp = ""
    if len(segments) >= 6:
        year, month, day = segments[1], segments[2], segments[3]
        hour, minute, second = segments[4], segments[5], segments[6] if len(segments) > 6 else "00"
        timestamp = f"{month}/{day}/{year} {hour}:{minute}:{second}"
    return station_number, station_name, timestamp

async def upload_to_discord(mp4_file):
    if mp4_file is None:
        print("Conversion failed. Skipping upload.")
        return
    channel = client.get_channel(secrets_file.channel_id)
    if channel:
        filename = os.path.basename(mp4_file)
        station_number, station_name, timestamp = parse_dispatch_filename(filename)

        embed = discord.Embed(
            title=f"Station {station_number} - {station_name}",
            description=timestamp,
            color=0xFF0000
        )

        role_name = station_number
        role = discord.utils.get(channel.guild.roles, name=role_name)
        mention = f"{role.mention}" if role else ""

        with open(mp4_file, 'rb') as f:
            await channel.send(
                content=f"{mention} {secrets_file.notify_text}".strip() if mention else None,
                embed=embed,
                file=discord.File(f)
            )

        print(f"[DISCORD] Uploaded: {filename}")
        if not role:
            print(f"Role '{role_name}' not found.")
        if secrets_file.delete_after_upload:
            threading.Thread(target=remove_when_released, args=(mp4_file,), daemon=True).start()
    else:
        print(f"Could not find channel with ID {secrets_file.channel_id}")

async def send_transcript(filename, text):
    channel = client.get_channel(secrets_file.channel_id)
    if channel:
        station_number, station_name, timestamp = parse_dispatch_filename(filename)
        embed = discord.Embed(
            title=f"Transcript - Station {station_number} - {station_name}",
            description=text,
            color=0x3498db
        )
        await channel.send(embed=embed)

TTD_TIMEOUT = getattr(secrets_file, 'ttd_timeout', 900)
TTD_LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'ttd_log.txt')

def kill_process_tree(pid):
    try:
        subprocess.run(['taskkill', '/F', '/T', '/PID', str(pid)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        print(f"Error killing process tree: {e}")

def clean_ttd_temp():
    import glob
    import tempfile
    temp_dir = tempfile.gettempdir()
    for entry in glob.glob(os.path.join(temp_dir, '_MEI*')):
        try:
            shutil.rmtree(entry)
            print(f"Cleaned TTD temp: {entry}")
        except Exception:
            pass

def kill_ttd_by_name(program_path):
    image_name = os.path.basename(program_path)
    result = subprocess.run(['taskkill', '/F', '/T', '/IM', image_name],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if result.returncode == 0:
        print(f"[TTD] Killed existing {image_name} instance(s)")
        time.sleep(1)

def launch_and_watch(program_path):
    global last_file_time
    program_directory = os.path.dirname(program_path)
    while True:
        kill_ttd_by_name(program_path)
        clean_ttd_temp()
        delete_amr_files(0)
        last_file_time = time.time()
        log = open(TTD_LOG_PATH, 'a', buffering=1)
        log.write(f"\n===== TTD launched {time.strftime('%Y-%m-%d %H:%M:%S')} =====\n")
        process = subprocess.Popen(program_path, cwd=program_directory,
                                   stdout=log, stderr=subprocess.STDOUT)
        locked_up = False
        while True:
            try:
                process.wait(timeout=30)
                break
            except subprocess.TimeoutExpired:
                if time.time() - last_file_time > TTD_TIMEOUT:
                    locked_up = True
                    kill_process_tree(process.pid)
                    process.wait()
                    break
        log.write(f"===== TTD exited {time.strftime('%Y-%m-%d %H:%M:%S')} with code {process.returncode} =====\n")
        log.close()
        if locked_up:
            print("TTD appears to have locked up (no new files in 15 minutes). Restarting...")
        elif process.returncode != 0:
            print(f"TTD has crashed (exit code {process.returncode}, see {TTD_LOG_PATH}). Relaunching...")
            kill_process_tree(process.pid)
        else:
            print("TTD has exited normally.")
            break
        time.sleep(10)

if __name__ == "__main__":
    observer = None
    observer_lock = threading.RLock()
    event_handler = MyHandler()
    startup_done = False

    def start_observer():
        global observer
        with observer_lock:
            if observer is not None:
                try:
                    observer.stop()
                    observer.join(timeout=5)
                except Exception:
                    pass
            observer = Observer()
            observer.schedule(event_handler, secrets_file.watch_folder, recursive=False)
            observer.start()
            print("[OBSERVER] Started watching: " + secrets_file.watch_folder)

    def monitor_observer():
        while True:
            time.sleep(30)
            with observer_lock:
                if observer is None or not observer.is_alive():
                    print("[OBSERVER] Died! Restarting...")
                    start_observer()

    intents = discord.Intents.default()
    intents.message_content = True
    client = discord.Client(intents=intents)

    @client.event
    async def on_ready():
        global startup_done
        print(f'We have logged in as {client.user}')
        if startup_done:
            print("[DISCORD] Reconnected; watchers and TTD already running")
            return
        startup_done = True

        start_observer()
        threading.Thread(target=monitor_observer, daemon=True).start()
        threading.Thread(target=sweep_amr_files, daemon=True).start()
        threading.Thread(target=kill_stuck_ffmpeg, daemon=True).start()

        if secrets_file.ttd_path != "":
            watchdog_thread = threading.Thread(target=launch_and_watch, args=(secrets_file.ttd_path,), daemon=True)
            watchdog_thread.start()

    try:
        client.run(secrets_file.key)
    finally:
        if observer:
            observer.stop()
            observer.join()
        if secrets_file.ttd_path != "":
            kill_ttd_by_name(secrets_file.ttd_path)

