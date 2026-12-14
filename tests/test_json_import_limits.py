"""JSON 导入按字节限制，不再按文件内商品数限制。"""
import json
from fastapi.testclient import TestClient
from catalog.app import create_app
from catalog.models import ImportBundle
from test_catalog import listing


def test_bundle_accepts_more_than_5000_products():
    """合法小文件即使包含 5001 件商品也必须通过导入模型校验。"""
    items = [listing().model_dump(mode='json')] * 5001
    value = ImportBundle.model_validate_json(json.dumps(dict(namespace='test', label='many', listings=items)))
    assert len(value.listings) == 5001


def test_import_accepts_above_old_20mb_and_rejects_above_100mb(tmp_path, monkeypatch):
    """真实请求走完正文读取及模型解析，不为体积测试写入大量重复商品。"""
    app = create_app(tmp_path/'catalog.db')
    calls = []
    def ingest(bundle, **kwargs):
        calls.append(bundle)
        return {'created': len(bundle.listings)}
    monkeypatch.setattr(app.state.catalog, 'ingest', ingest)
    with TestClient(app) as client:
        raw = json.dumps(dict(namespace='test', label='large', listings=[listing().model_dump(mode='json')]))
        response = client.post('/api/imports', content=raw+' '*(21*1024*1024), headers={'content-type':'application/json'})
        assert response.status_code == 200, response.text
        assert len(calls) == 1
        response = client.post('/api/imports', content='{}', headers={'content-type':'application/json', 'content-length':str(100*1024*1024+1)})
        assert response.status_code == 413
        assert len(calls) == 1


def test_chunked_import_cannot_bypass_size_limit(tmp_path, monkeypatch):
    """缺少 Content-Length 时仍通过实际读取字节数执行相同上限。"""
    monkeypatch.setattr('catalog.app.IMPORT_MAX_BYTES', 1024)
    app = create_app(tmp_path/'catalog.db')
    with TestClient(app) as client:
        response = client.post('/api/imports', content=iter([b' '*600, b' '*600]), headers={'content-type':'application/json'})
        assert response.status_code == 413
