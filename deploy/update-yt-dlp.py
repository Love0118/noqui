#!/usr/bin/env python3
"""Validate a stable yt-dlp release before making it available to Noqui."""

import datetime
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import signal
import subprocess
import tempfile
import urllib.request


RELEASES = 'https://github.com/yt-dlp/yt-dlp/releases/download/'
LATEST = 'https://api.github.com/repos/yt-dlp/yt-dlp/releases/latest'
ROOT = Path('/opt/noqui/tools/noqui-yt-dlp')
MAX_SOURCE = 25 * 1024 * 1024
FORMAT = 'bestaudio[ext=webm][abr<=80]/bestaudio[ext=webm]/bestaudio[ext=m4a]'
CLIP_SECONDS = 120
# These sources exercised both paths during the December 7 downloader incident.
PROBE_VIDEOS = (('fvcLd2SdSV8', False), ('H_RA0Oop4E4', True))


def fetch(url, limit):
    request = urllib.request.Request(url, headers={'User-Agent': 'noqui-downloader-update'})
    with urllib.request.urlopen(request, timeout=20) as response:
        payload = response.read(limit + 1)
    if len(payload) > limit:
        raise ValueError('Release response exceeds its size limit')
    return payload


def version(value):
    if not re.fullmatch(r'\d{4}\.\d{2}\.\d{2}', value):
        raise ValueError('Unexpected stable release version')
    return datetime.date.fromisoformat(value.replace('.', '-'))


def latest_asset(release):
    tag = release['tag_name']
    version(tag)
    if release['draft'] or release['prerelease']:
        raise ValueError('Expected a published stable release')
    asset, = [item for item in release['assets'] if item['name'] == 'yt-dlp']
    sha = asset['digest']
    url = RELEASES + tag + '/yt-dlp'
    if asset['browser_download_url'] != url or not re.fullmatch(r'sha256:[0-9a-f]{64}', sha or ''):
        raise ValueError('Official Unix asset URL or SHA-256 is missing')
    return tag, url, sha.removeprefix('sha256:')


def run(stage, args, folder, binary, timeout, output_limit=8 * 1024 * 1024):
    account = pwd.getpwnam('noqui')
    env = {'PATH': '/usr/bin:/bin', 'HOME': str(folder), 'TMPDIR': str(folder),
           'NOQUI_YT_DLP_REAL': str(binary), 'NODE_OPTIONS': '--max-old-space-size=384'}
    with tempfile.TemporaryFile() as stdout:
        proc = subprocess.Popen(args, cwd=folder, env=env, user=account.pw_uid, group=account.pw_gid,
                                extra_groups=os.getgrouplist(account.pw_name, account.pw_gid),
                                stdin=subprocess.DEVNULL, stdout=stdout, stderr=subprocess.DEVNULL,
                                start_new_session=True)
        try:
            status = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
            raise RuntimeError(f'{stage} timed out') from None
        if status:
            # yt-dlp diagnostics may contain signed media URLs. Report only the stage and status.
            raise RuntimeError(f'{stage} exited with status {status}')
        stdout.seek(0)
        result = stdout.read(output_limit + 1)
        if len(result) > output_limit:
            raise RuntimeError(f'{stage} exceeded its output limit')
        return result


def verify_source(binary, scratch, video, clipped):
    cookie = os.environ['NOQUI_YOUTUBE_COOKIES_FILE']
    ffmpeg = os.environ.get('NOQUI_FFMPEG', '/usr/bin/ffmpeg')
    ffprobe = os.environ.get('NOQUI_FFPROBE', '/usr/bin/ffprobe')
    wrapper = os.environ['NOQUI_YT_DLP']
    account = pwd.getpwnam('noqui')
    with tempfile.TemporaryDirectory(prefix='ingest-', dir=scratch) as temp:
        folder = Path(temp)
        os.chown(folder, account.pw_uid, account.pw_gid)
        base = [wrapper, '--ignore-config', '--use-extractors', 'youtube', '--js-runtimes', 'node',
                '--no-playlist', '--socket-timeout', '15', '--retries', '1', '--fragment-retries', '1',
                '--no-progress', '-f', FORMAT, '--cookies', cookie]
        url = 'https://www.youtube.com/watch?v=' + video
        info = json.loads(run('metadata', base + ['--skip-download', '--dump-single-json', '--', url],
                              folder, binary, 40))
        duration = float(info['duration'])
        if info['id'] != video or info.get('_type', 'video') != 'video' or info.get('is_live') or not 0 < duration <= 360:
            raise ValueError('Probe source is not a supported video')
        if (duration > CLIP_SECONDS) != clipped:
            raise ValueError('Probe source no longer exercises the expected duration')
        for key in ('webpage_url', 'original_url', 'automatic_captions', 'subtitles'):
            info.pop(key, None)
        resolved = folder / 'resolved.json'
        with resolved.open('x', encoding='utf-8') as output:
            os.fchmod(output.fileno(), 0o600)
            os.fchown(output.fileno(), account.pw_uid, account.pw_gid)
            json.dump(info, output)
        source, encoded = folder / 'source.media', folder / 'audio.ogg'
        args = base + ['--max-filesize', str(MAX_SOURCE), '--load-info-json', str(resolved), '-o', str(source)]
        if clipped:
            args += ['--download-sections', f'*0-{CLIP_SECONDS}', '--ffmpeg-location', ffmpeg]
        run('download', args, folder, binary, 50)
        if not 0 < source.stat().st_size <= MAX_SOURCE:
            raise ValueError('Probe source size is outside the ingest limit')
        source_info = json.loads(run('sourceprobe', [ffprobe, '-v', 'error', '-show_entries',
                                                    'format=format_name,duration', '-of', 'json', str(source)],
                                     folder, binary, 10))['format']
        if (source_info['format_name'] not in ('matroska,webm', 'mov,mp4,m4a,3gp,3g2,mj2')
                or not 0 < float(source_info['duration']) <= 360.05):
            raise ValueError('Probe source failed container or duration validation')
        run('encode', [ffmpeg, '-nostdin', '-v', 'error', '-protocol_whitelist', 'file,pipe', '-i', str(source),
                       '-map', '0:a:0', '-map_metadata', '-1', '-map_chapters', '-1', '-vn', '-c:a', 'libopus',
                       '-b:a', '48k', '-vbr', 'constrained', '-ac', '2', '-ar', '48000', '-application', 'audio',
                       '-compression_level', '8', '-threads', '1', '-t', str(CLIP_SECONDS), str(encoded)], folder, binary, 30)
        result = json.loads(run('verify', [ffprobe, '-v', 'error', '-show_entries',
                                'stream=codec_name,sample_rate,channels:format=duration', '-of', 'json', str(encoded)],
                                folder, binary, 10))
        if (result['streams'] != [{'codec_name': 'opus', 'sample_rate': '48000', 'channels': 2}]
                or not abs(float(result['format']['duration']) - min(duration, CLIP_SECONDS)) < 2):
            raise ValueError('Probe audio failed Opus format or duration validation')
        print(f'Probe {video}: metadata, download and Opus passed ({result["format"]["duration"]} s)', flush=True)


def update(root, scratch):
    current = root / 'current'
    current_tag = current.readlink().name if current.is_symlink() else None
    if current.exists() and current_tag is None:
        raise ValueError('Current runtime path is not managed by this updater')
    tag, url, sha = latest_asset(json.loads(fetch(LATEST, 2 * 1024 * 1024)))
    if current_tag and (current / 'yt-dlp').is_file() and version(tag) <= version(current_tag):
        print(f'yt-dlp {current_tag} is up to date', flush=True)
        return

    payload = fetch(url, 8 * 1024 * 1024)
    if hashlib.sha256(payload).hexdigest() != sha:
        raise ValueError('Official yt-dlp SHA-256 did not match')
    releases = root / 'releases'
    releases.mkdir(mode=0o755, exist_ok=True)
    releases.chmod(0o755)  # The service umask is private, but Noqui must traverse this directory.
    with tempfile.TemporaryDirectory(prefix='.candidate-', dir=releases) as temp:
        candidate = Path(temp)
        candidate.chmod(0o755)
        binary = candidate / 'yt-dlp'
        binary.write_bytes(payload)
        binary.chmod(0o755)
        if run('version', [str(binary), '--version'], scratch, binary, 10, 256).decode().strip() != tag:
            raise ValueError('Executable version did not match release metadata')
        for video, clipped in PROBE_VIDEOS:
            verify_source(binary, scratch, video, clipped)

        installed = releases / tag
        if installed.exists():
            if hashlib.sha256((installed / 'yt-dlp').read_bytes()).hexdigest() != sha:
                raise ValueError('Existing version has a different SHA-256')
        else:
            candidate.rename(installed)
        # Keep the previous version on disk for rollback. Switching the symlink needs no service restart.
        link = releases / '.next'
        link.unlink(missing_ok=True)
        link.symlink_to(Path('releases') / tag)
        link.replace(current)
    print(f'Activated yt-dlp {tag} (previous: {current_tag or "none"}, sha256: {sha})', flush=True)


if __name__ == '__main__':
    import fcntl
    import sys
    try:
        runtime = Path(os.environ['RUNTIME_DIRECTORY'])
        with (runtime / 'update.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with tempfile.TemporaryDirectory(prefix='check-', dir=runtime) as temp:
                scratch = Path(temp)
                scratch.chmod(0o711)
                update(ROOT, scratch)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as error:
        print(f'yt-dlp update failed: {error}. The active version was retained.', file=sys.stderr, flush=True)
        sys.exit(1)
