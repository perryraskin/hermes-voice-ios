"""Play reviewed test audio into a nearby test phone during one fresh Live call."""
import argparse
import json
import statistics
import os
from pathlib import Path
import re
import subprocess
import time


def wait_for_audio(log, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        line = log.readline()
        if not line:
            time.sleep(.05)
            continue
        if 'live microphone digital_silence' in line:
            raise SystemExit('Digital silence. Check mirroring and microphone routing.')
        if 'live closed voice=' in line or 'live started voice=' in line:
            raise SystemExit('Call changed. Stopping test.')
        match = re.search(r'last_caption_to_first_pcm_ms=(\d+)', line)
        if match:
            return int(match.group(1))
    raise SystemExit('No native audio detected before timeout. Check the transcript.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('clips', nargs='+', type=Path)
    parser.add_argument('--player', default='afplay', help='Audio player executable taking one file path')
    parser.add_argument('--log', type=Path, default=Path.home() / '.config/hermes-voice/requests.log')
    parser.add_argument('--gap', type=float, default=6, help='Seconds after first audio before the next clip')
    parser.add_argument('--timeout', type=float, default=20)
    parser.add_argument('--report', type=Path, help='Aggregate timings and clip indexes only')
    parser.add_argument('--max-ms', type=int, help='Fail after playback if any turn exceeds this budget')
    args = parser.parse_args()
    if args.report and (args.report.exists() or args.report.is_symlink()):
        parser.error('Choose a new report path.')
    timings = []
    if not all(p.is_file() for p in args.clips) or args.gap < 0 or args.timeout <= 0:
        parser.error('Provide readable clips and valid timing settings.')
    with args.log.open() as log:
        for i, clip in enumerate(args.clips, 1):
            # Stop if the relay closed or another call started between prompts.
            if not os.path.samefile(log.fileno(), args.log):
                raise SystemExit('Log rotated. Restart with a fresh test call.')
            log.seek(0)
            sessions = [line for line in log if 'live started voice=' in line or 'live closed voice=' in line]
            if not sessions or 'live started voice=' not in sessions[-1] or 'voice=jarvis' in sessions[-1]:
                raise SystemExit('Start one native GPT Live test call before playback.')
            if i == 1:
                start = sessions[-1]
            if sessions[-1] != start:
                raise SystemExit('Test session changed.')
            subprocess.run([args.player, str(clip.resolve())], check=True, timeout=60)
            elapsed = wait_for_audio(log, args.timeout)
            timings.append(elapsed)
            print(f'Clip {i} first host audio {elapsed} ms after last caption', flush=True)
            if args.report:
                if i == 1:
                    output = args.report.open('x')
                output.seek(0)
                output.write(json.dumps(dict(expected=len(args.clips), completed=i,
                    last_caption_to_first_pcm_ms=timings, median_ms=statistics.median(timings),
                    max_ms=max(timings)), indent=2) + '\n')
                output.truncate()
                output.flush()
                if i == len(args.clips):
                    output.close()
            time.sleep(args.gap)
    if args.max_ms is not None and max(timings) > args.max_ms:
        raise SystemExit('Speech latency exceeded budget. Check the transcript.')
    print('Check each input and reply in the phone transcript. Audio timing alone cannot verify correctness.')


if __name__ == '__main__':
    main()
