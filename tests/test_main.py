"""main.py: the options it hands yt-dlp, and the files it reports after a real download."""

import contextlib
import functools
import http.server
import shutil
import subprocess
import threading
import time

import pytest

import main


class TestDownloadedFiles:
    def test_a_single_video(self):
        info = {'requested_downloads': [{'filepath': '/out/a.mkv'}]}
        assert main.downloaded_files(info) == ['/out/a.mkv']

    def test_a_playlist_reports_each_entry(self):
        info = {
            'entries': [
                {'requested_downloads': [{'filepath': '/out/a.mkv'}]},
                None,
                {'title': 'failed, nothing recorded'},
                {'requested_downloads': [{'filepath': '/out/b.mkv'}]},
            ]
        }
        assert main.downloaded_files(info) == ['/out/a.mkv', '/out/b.mkv']

    def test_a_concatenated_playlist_reports_its_one_output(self):
        info = {
            'requested_downloads': [{'filepath': '/out/joined.mkv'}],
            'entries': [{'requested_downloads': [{'filepath': '/out/part.mkv'}]}],
        }
        assert main.downloaded_files(info) == ['/out/joined.mkv']

    def test_nested_playlists(self):
        info = {'entries': [{'entries': [{'requested_downloads': [{'filepath': '/out/deep.mkv'}]}]}]}
        assert main.downloaded_files(info) == ['/out/deep.mkv']

    @pytest.mark.parametrize('info', [None, {}, {'entries': None}, {'requested_downloads': [{}]}])
    def test_nothing_downloaded(self, info):
        assert main.downloaded_files(info) == []


class TestBuildOptions:
    def test_youtube_falls_back_to_visionos_last(self):
        clients = main.build_options('/out', is_youtube=True)['extractor_args']['youtube']['player_client']
        assert clients[0] == 'web_safari'
        assert clients[-1] == 'visionos'

    def test_youtube_caps_the_format_and_allows_playlists(self):
        options = main.build_options('/out', is_youtube=True)
        assert 'height<=?1080' in options['format']
        assert options['noplaylist'] is False

    def test_other_sites_keep_the_default_format_and_one_video(self):
        options = main.build_options('/out', is_youtube=False)
        assert 'format' not in options
        assert 'extractor_args' not in options
        assert options['noplaylist'] is True

    def test_output_goes_into_the_given_directory(self):
        assert main.build_options('/out', is_youtube=False)['outtmpl'].startswith('/out/')


@pytest.fixture
def served_video(tmp_path):
    """A one-second clip served over HTTP from a local server."""
    if shutil.which('ffmpeg') is None:
        pytest.skip('needs ffmpeg')
    root = tmp_path / 'served'
    root.mkdir()
    subprocess.run(
        [
            'ffmpeg',
            '-loglevel',
            'error',
            '-f',
            'lavfi',
            '-i',
            'testsrc=duration=1:size=64x64:rate=10',
            '-pix_fmt',
            'yuv420p',
            str(root / 'clip.mp4'),
        ],
        check=True,
    )
    with serve(root, QuietHandler) as base_url:
        yield f'{base_url}/clip.mp4'


@pytest.fixture
def served_hls(tmp_path):
    """A four-second clip served over HTTP as an HLS playlist of eight segments."""
    if shutil.which('ffmpeg') is None:
        pytest.skip('needs ffmpeg')
    root = tmp_path / 'served'
    root.mkdir()
    subprocess.run(
        [
            'ffmpeg',
            '-loglevel',
            'error',
            '-f',
            'lavfi',
            '-i',
            'testsrc=duration=4:size=64x64:rate=10',
            '-pix_fmt',
            'yuv420p',
            '-g',
            '5',
            '-hls_time',
            '0.5',
            '-hls_list_size',
            '0',
            '-hls_playlist_type',
            'vod',
            str(root / 'clip.m3u8'),
        ],
        check=True,
    )
    SegmentCountingHandler.in_flight = 0
    SegmentCountingHandler.most_in_flight = 0
    with serve(root, SegmentCountingHandler) as base_url:
        yield f'{base_url}/clip.m3u8'


@contextlib.contextmanager
def serve(root, handler_class):
    """Serve ``root`` over HTTP on a free local port, yielding its base URL."""
    handler = functools.partial(handler_class, directory=str(root))
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}'
    finally:
        server.shutdown()
        server.server_close()


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002 - the base class names it `format`
        pass


class SegmentCountingHandler(QuietHandler):
    """Records the most segment requests that were ever being served at once."""

    lock = threading.Lock()
    in_flight = 0
    most_in_flight = 0

    def do_GET(self):
        if not self.path.endswith('.ts'):
            super().do_GET()
            return
        cls = SegmentCountingHandler
        with cls.lock:
            cls.in_flight += 1
            cls.most_in_flight = max(cls.most_in_flight, cls.in_flight)
        try:
            # Holds each segment open long enough for concurrent requests to overlap.
            time.sleep(0.2)
            super().do_GET()
        finally:
            with cls.lock:
                cls.in_flight -= 1


def test_download_reports_the_file_it_wrote(served_video, tmp_path):
    output = tmp_path / 'downloads'
    output.mkdir()
    (output / 'an older download.mkv').write_bytes(b'not this one')

    paths = main.download_video_with_library(served_video, str(output), is_youtube=False)

    assert len(paths) == 1
    assert paths[0].endswith('.mkv')
    assert 'older' not in paths[0]
    assert (output / paths[0]).stat().st_size > 0


def test_hls_segments_download_in_parallel_into_one_intact_file(served_hls, tmp_path):
    paths = main.download_video_with_library(served_hls, str(tmp_path), is_youtube=False)

    assert len(paths) == 1
    assert SegmentCountingHandler.most_in_flight > 1
    probe = subprocess.run(
        [
            'ffprobe',
            '-v',
            'error',
            '-count_frames',
            '-select_streams',
            'v:0',
            '-show_entries',
            'stream=nb_read_frames',
            '-of',
            'csv=p=0',
            paths[0],
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert int(probe.stdout) == 40


def test_a_failed_download_reports_nothing(tmp_path, capsys):
    paths = main.download_video_with_library('http://127.0.0.1:9/missing.mp4', str(tmp_path), is_youtube=False)

    assert paths == []
    assert 'without writing a video file' in capsys.readouterr().out


def test_main_rejects_a_missing_url(capsys):
    with pytest.raises(SystemExit):
        main.main([])
    assert 'url' in capsys.readouterr().err
