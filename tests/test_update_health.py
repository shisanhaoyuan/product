"""Exercise deployment readiness checks with a simulated clock and service."""
from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]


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
