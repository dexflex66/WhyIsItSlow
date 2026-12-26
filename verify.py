"""Verify the recorded experiment matrix without running any external program."""
import json
from pathlib import Path

here = Path(__file__).resolve().parent
pins = json.loads((here/'versions.json').read_text())
expected = {v+'-'+kind for v in pins for kind in
            ['disconnect-1','disconnect-2','repeat','unsub','long']}
expected.update(['0.117.0-strict','0.120.0-strict'])
files = sorted((here/'evidence').glob('*.json'))
if {p.stem for p in files} != expected or not __debug__:
    raise SystemExit("Check evidence files and run without Python optimization")
n = 0
for path in files:
    r = json.loads(path.read_text())
    v, kind = path.stem.split('-',1)
    assert r['version'] == 'codex-cli '+v and r['binary_sha256'] == pins[v]['binary_sha256']
    assert r['original_exit'] == 0 and r['original']['command_exit'] == 0
    assert r['original']['descendants'] and r['original']['verdict'] == 'none_observed'
    assert not r['helper_alive_after_shutdown']
    assert r['unload_delay_config_s'] == (0 if v=='0.180.0' and kind!='long' else None)
    assert len(r['trace']) == {'repeat':3, 'long':8, 'strict':3}.get(kind,4)
    for i,x in enumerate(r['trace']):
        n += 1
        assert x['probe_match']
        old = v=='0.117.0' and kind!='unsub'
        if kind=='repeat':
            assert x['remaining']==x['threads_loaded']==x['helpers_alive_ps']==(i+1 if old else 0)
        else:
            retained = old or (v=='0.180.0' and kind=='long' and i<6)
            assert x['remaining']==int(x['thread_loaded'])==int(x['probe_alive_ps'])==int(retained)
        assert x['state']==('released' if not x['remaining'] else
                            'waiting' if x.get('wait_s',x.get('time_s')) < r['budget_s'] else 'over_budget')
    print(path.stem, ' '.join(str(x['remaining']) for x in r['trace']))
print(f'Validated {len(files)} runs and {n} observations. All services exited with no observed survivors.')
