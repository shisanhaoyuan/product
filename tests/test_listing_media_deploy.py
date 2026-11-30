import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location('configure_listing_media', Path(__file__).resolve().parents[1] / 'deploy/configure_listing_media.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_patch_preserves_existing_server_and_is_idempotent():
    original = '# site\nserver {\n listen 443 ssl;\n location / { proxy_pass http://127.0.0.1:8765; }\n}\n'
    updated = module.patch_configuration(original)
    assert module.patch_configuration(updated) == updated
    assert 'location / { proxy_pass http://127.0.0.1:8765; }' in updated
    assert 'listen 443 ssl;' in updated
    assert 'gzip off;' in updated and 'location ^~ /api/listing-media/' in updated
    for field in ('body_bytes_sent', 'content_length', 'request_time', 'completion', 'upstream_status'):
        assert field in updated


@pytest.mark.parametrize('original', [
    'server { location /api/listing-media/ {} proxy_pass http://127.0.0.1:8765; }',
    'server {}\nserver {}',
    'server { proxy_pass http://different-server; }',
    module.MARKER + '\nserver {}',
])
def test_patch_refuses_ambiguous_or_custom_config(original):
    with pytest.raises(ValueError):
        module.patch_configuration(original)


def test_failed_nginx_validation_restores_original_file(tmp_path, monkeypatch):
    original = 'server { location / { proxy_pass http://127.0.0.1:8765; } }\n'
    config = tmp_path / 'jiwu_https.conf'
    config.write_text(original)
    monkeypatch.setattr(module.os, 'geteuid', lambda: 0)
    monkeypatch.setattr(module.shutil, 'which', lambda _: '/mock/nginx')
    monkeypatch.setattr('sys.argv', ['configure_listing_media.py', '--config', str(config)])
    calls = []
    def run(command, **kwargs):
        calls.append(command)
        if len(calls) == 2:
            assert module.LOCATION in config.read_text()
            raise module.subprocess.CalledProcessError(1, command)
        if len(calls) > 2:
            assert config.read_text() == original
    monkeypatch.setattr(module.subprocess, 'run', run)
    with pytest.raises(SystemExit, match='已恢复原配置'):
        module.main()
    assert config.read_text() == original
    backups = list(tmp_path.glob('*.backup-*'))
    assert len(backups) == 1 and backups[0].read_text() == original
    assert calls[-1] == ['/mock/nginx', '-s', 'reload']
