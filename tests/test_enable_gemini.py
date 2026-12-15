import importlib.util
from pathlib import Path
import pytest


def module():
    spec = importlib.util.spec_from_file_location('enable_gemini', Path(__file__).resolve().parents[1]/'deploy/enable-gemini.py')
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


def config(model, key):
    return ('CATALOG_LISTING_AI_ENABLED=1\nCATALOG_LISTING_AI_MODEL='+model+
            '\nCATALOG_LISTING_AI_KEY='+key+'\nCATALOG_LISTING_AI_BASE_URL=https://ai.example.test/v1\n')


@pytest.mark.parametrize('named', [False, True])
def test_import_only_gemini_preserves_gpt_and_stage(tmp_path, named):
    helper=module()
    prod, stage=tmp_path/'prod.env', tmp_path/'stage.env'
    prod.write_text('CATALOG_DATABASE_URL=production-db\n'+config('gpt-6-astra','gpt-key'))
    stage.write_text('CATALOG_ENVIRONMENT=staging\nCATALOG_DATABASE_URL=staging-db\n'
                    + (config('gemini-4-neon','gemini-key').replace('CATALOG_LISTING_AI_','CATALOG_LISTING_AI_GEMINI_')
                       if named else config('gemini-4-neon','gemini-key')))
    original, other=prod.read_bytes(), stage.read_bytes()
    helper.restore(prod,stage,tmp_path,tmp_path)
    values=helper.read(prod)
    assert values['GPT_KEY'] == values['KEY'] == 'gpt-key'
    assert values['GEMINI_KEY'] == 'gemini-key'
    assert values['GEMINI_MODEL'] == 'gemini-4-neon' and values['CHANNEL'] == 'gpt'
    assert b'staging-db' not in prod.read_bytes()
    assert b'CATALOG_ENVIRONMENT' not in prod.read_bytes()
    assert stage.read_bytes() == other
    assert prod.stat().st_mode & 0o077 == 0
    backups=list(tmp_path.glob('prod.env.ai-backup-*'))
    assert len(backups)==1 and backups[0].read_bytes()==original
    assert backups[0].stat().st_mode & 0o077 == 0
    saved=prod.read_bytes()
    helper.restore(prod,stage,tmp_path,tmp_path)
    assert prod.read_bytes()==saved
    assert len(list(tmp_path.glob('prod.env.ai-backup-*')))==1


def test_missing_gemini_cannot_overwrite_production(tmp_path):
    helper=module()
    prod, stage=tmp_path/'prod.env', tmp_path/'stage.env'
    prod.write_text(config('gpt-6-astra','gpt-key'))
    stage.write_text('')
    before=prod.read_bytes()
    with pytest.raises(ValueError):
        helper.restore(prod,stage,tmp_path,tmp_path)
    assert prod.read_bytes()==before
