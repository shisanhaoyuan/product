"""Exercise deployment readiness checks with a simulated clock and service."""
from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_order_settings_work_in_backup_and_update_preflight(tmp_path, monkeypatch):
    import os
    import sys
    from catalog.config import load_env_file

    path = tmp_path / 'jiwu.env'
    settings = {
        'ORDER_API_BASE': 'http://127.0.0.1:13100',
        'ORDER_API_KEY': 'test-private-key==',
        'ORDER_API_WRITE_ENABLED': '1',
        'ORDER_API_AUTO_SYNC': '0',
        'CATALOG_AUTH_ENABLED': '1',
        'CATALOG_COOKIE_SECURE': '1',
        'CATALOG_DATABASE_URL': 'postgresql://localhost/test',
        'CATALOG_PUBLIC_ORIGIN': 'https://test.invalid',
        'CATALOG_IMAGE_STORAGE': 'filesystem',
        'CATALOG_IMAGE_ROOT': '/www/server/jiwu-data/images',
    }
    path.write_text(''.join(f'{key}={value}\n' for key, value in settings.items()))
    path.chmod(0o600)
    for key in settings:
        monkeypatch.setenv(key, '')
    load_env_file(path)
    assert all(os.environ[k] == v for k,v in settings.items())

    # Run only the preflight snippet, never the actual service or backup commands.
    script = (ROOT / 'deploy/update-git.sh').read_text()
    marker = "origin=$(runuser -u jiwu -- .venv/bin/python - <<'PY'\n"
    assert script.index(marker) < script.index('systemctl stop')
    snippet = script.split(marker, 1)[1].split('\nPY\n', 1)[0]
    def preflight():
        return subprocess.run([sys.executable, '-c', snippet.replace('/etc/jiwu.env', str(path))],
                              cwd=ROOT, capture_output=True, text=True)
    result = preflight()
    assert result.returncode == 0 and result.stdout.strip() == settings['CATALOG_PUBLIC_ORIGIN']
    path.write_text(path.read_text() + 'ORDER_API_UNKNOWN=test-private-key\n')
    result = preflight()
    assert result.returncode != 0 and '第 11 行' in result.stderr
    assert not result.stdout and 'test-private-key' not in result.stderr


@pytest.mark.parametrize('bad', ['PATH=secret', 'ORDER_API_KEY="secret', 'ORDER_API_KEY=secret extra'])
def test_bad_config_does_not_apply_partial_settings_or_print_secrets(tmp_path, monkeypatch, bad):
    import os
    from catalog.config import load_env_file
    path = tmp_path / 'private.env'
    path.write_text(f'ORDER_API_WRITE_ENABLED=1\n{bad}\n')
    monkeypatch.setenv('ORDER_API_WRITE_ENABLED', '0')
    path.chmod(0o644)
    with pytest.raises(ValueError, match='600'):
        load_env_file(path)
    path.chmod(0o600)
    with pytest.raises(ValueError, match='第 2 行') as error:
        load_env_file(path)
    assert 'secret' not in str(error.value)
    assert os.environ['ORDER_API_WRITE_ENABLED'] == '0'


@pytest.mark.parametrize(('ready_after', 'state', 'timeout', 'expected'), [
    (26, 'active', 300, 0),  # Migration outlasts the previous 20-second window.
    (0, 'active', 300, 0),
    (0, 'failed', 300, 1),  # A dead service must not wait five minutes.
    (999, 'active', 3, 1),  # A hung startup still has a deadline.
])
def test_deploy_waits_for_readiness(tmp_path, ready_after, state, timeout, expected):
    source = (ROOT / 'deploy/update-git.sh').read_text()
    helper = source[source.index('wait_for_health() {'):source.index('main() {')]
    script = helper + '''
SECONDS=0
requests=0
systemctl() {
  if [[ $1 == show ]]; then printf '%s\\n' "$TEST_STATE"; return 0; fi
  [[ $TEST_STATE == active ]]
}
curl() {
  requests=$((requests + 1))
  if (( requests > READY_AFTER )); then printf '{"ok":true}'; return 0; fi
  printf 'Connection refused\\n' >&2
  return 7
}
sleep() { SECONDS=$((SECONDS + 1)); }
wait_for_health https://example.com "$TEST_OUTPUT" "$TEST_TIMEOUT"
result=$?
printf 'requests=%s elapsed=%s\\n' "$requests" "$SECONDS"
exit "$result"
'''
    import os
    result = subprocess.run(['bash', '-c', script], text=True, capture_output=True,
                            env=os.environ | dict(TEST_STATE=state, READY_AFTER=str(ready_after),
                                                 TEST_OUTPUT=str(tmp_path), TEST_TIMEOUT=str(timeout)))
    assert result.returncode == expected, result.stdout + result.stderr
    if expected == 0:
        assert '"ok":true' in (tmp_path / 'health.json').read_text()
        assert f'requests={ready_after + 1} ' in result.stdout
    elif state == 'failed':
        assert 'requests=0 elapsed=0' in result.stdout
    else:
        assert '3 秒内未通过' in result.stderr
        assert 'Connection refused' in (tmp_path / 'health-error.txt').read_text()
