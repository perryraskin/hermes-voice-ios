"""Play reviewed test audio into a nearby test phone during one fresh Live call."""
import argparse
from contextlib import ExitStack
import json
import statistics
import os
from pathlib import Path
import re
import subprocess
import time


def wait_for_audio(log, timeout):
    deadline = time.monotonic() + timeout
    stages = {}
    while time.monotonic() < deadline:
        line = log.readline()
        if not line:
            time.sleep(.05)
            continue
        if 'live microphone digital_silence' in line:
            raise SystemExit('Digital silence. Check mirroring and microphone routing.')
        if 'live closed voice=' in line or 'live started voice=' in line:
            raise SystemExit('Call changed. Stopping test.')
        check = re.search(r'live reply check reused=(True|False) wait_ms=(\d+)', line)
        if check:
            stages['reply_check_reused'] = check.group(1) == 'True'
            stages['reply_check_wait_ms'] = int(check.group(2))
        if 'live restarting early read after continuation' in line:
            stages['restarted'] = True
        if 'live early read lead_ms=' in line:
            for key, value in re.findall(r'\b(lead_ms|audio_wait_ms|lookup_wait_ms)=(\d+)', line):
                stages[key] = int(value)
            stages['caption_reused'] = 'caption_reused=True' in line
        if 'live suppressed speech' in line:
            drain = re.search(r'drain_ms=(\d+)', line)
            if drain:
                stages['drain_ms'] = int(drain.group(1))
        if 'live result injection timeout' in line:
            stages['ack_timeout'] = True
        match = re.search(r'last_caption_to_first_pcm_ms=(\d+)', line)
        if match:
            return int(match.group(1)), stages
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
    timings, breakdown = [], []
    if not all(p.is_file() for p in args.clips) or args.gap < 0 or args.timeout <= 0:
        parser.error('Provide readable clips and valid timing settings.')
    with args.log.open() as log, ExitStack() as resources:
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
            elapsed, stages = wait_for_audio(log, args.timeout)
            breakdown.append(stages)
            timings.append(elapsed)
            print(f'Clip {i} first host audio {elapsed} ms after last caption', flush=True)
            if args.report:
                if i == 1:
                    output = resources.enter_context(args.report.open('x'))
                output.seek(0)
                output.write(json.dumps(dict(expected=len(args.clips), completed=i,
                    last_caption_to_first_pcm_ms=timings, median_ms=statistics.median(timings),
                    max_ms=max(timings), stages=breakdown), indent=2) + '\n')
                output.truncate()
                output.flush()
            time.sleep(args.gap)
    if args.max_ms is not None and max(timings) > args.max_ms:
        raise SystemExit('Speech latency exceeded budget. Check the transcript.')
    print('Check each input and reply in the phone transcript. Audio timing alone cannot verify correctness.')


if __name__ == '__main__':
    main()
