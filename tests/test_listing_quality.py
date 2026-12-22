"""Exercise the authenticated store route with Walmart's two documented score shapes."""
import json

import httpx
import pytest

from catalog import listing_quality as quality
from catalog.walmart_publishing_client import WalmartPublishingClient
from test_store_items import offers, ca_offers
from test_walmart_accounts import vault, SECRET, TOKEN


def test_store_overview_does_not_read_skus_and_expansion_reuses_summary(ca_offers):
    c, remote, sid, _ = ca_offers
    paths = []
    def handler(req):
        if not req.url.path.startswith(quality.BASE):
            return remote.handler(req)
        paths.append(req.url.path)
        if req.url.path.endswith('/score'):
            return httpx.Response(200, json={'payload': {'listingQuality': 32.13, 'score': {'ratingReviewScore': 0}}})
        return httpx.Response(200, json={'payload': [{'sku': 'CA01'}]})
    c.app.state.walmart_publisher = WalmartPublishingClient(httpx.MockTransport(handler))
    url = f'/api/store-items/{sid}/quality'
    overview = c.get(url, params={'scope':'summary'}).json()
    assert overview['summary']['reviews'] == 0 and 'items' not in overview
    assert c.get(url, params={'scope':'summary'}).json() == overview
    assert paths == [quality.BASE + '/score']
    details = c.get(url, params={'scope':'items'}).json()
    assert 'summary' not in details and details['items'][0]['sku'] == 'CA01'
    assert paths == [quality.BASE + '/score', quality.BASE + '/items']


@pytest.mark.parametrize('fixture,market', [('offers', 'us'), ('ca_offers', 'ca')])
def test_scores_filters_issues_and_cache(request, fixture, market):
    c, remote, sid, _ = request.getfixturevalue(fixture)
    seen = []
    def handler(req):
        assert req.headers['WM_MARKET'] == market
        if market == 'ca':
            assert req.headers['WM_GLOBAL_VERSION'] == '3.1'
        if not req.url.path.startswith(quality.BASE):
            return remote.handler(req)
        seen.append(req)
        assert req.headers['authorization'].startswith('Basic ')
        assert req.headers['WM_SEC.ACCESS_TOKEN'] == TOKEN
        if req.url.path == quality.BASE+'/score':
            assert req.method == 'GET'
            return httpx.Response(200, json={'payload':{'listingQuality':44.7,'score':{'contentScore':64.24}}})
        assert req.method == 'POST' and req.url.path == quality.BASE+'/items'
        assert json.loads(req.content) == {'query':{'field':'sku','value':'W 123'}, 'filters':[
            {'field':'productType','op':'equals','values':['Music']},
            {'field':'qualityScorePercentage','op':'between','values':[0,70]}]}
        return httpx.Response(200, json={'status':'OK','totalItems':'1','nextCursor':'unused','payload':[{
            'sku':'W 123','productType':'Music','sellerId':SECRET,
            'qualityScoreData':{'score':15.5,'values':[{'scoreType':'content & Discoverability','scoreValue':62},
                {'scoreType':'offer','scoreValue':0},{'scoreType':'Rating & Reviews','scoreValue':None}]},
            'scoreDetails':{'contentAndDiscoverability':{'issues':[
                {'issueCount':0,'attributeName':'material'},
                {'issueCount':1,'attributeName':'capacity','isEditable':True,'issues':[{'title':'MISSING','value':'Missing'}]}]},
                'offer':{'price':{'issueTitle':'Price Not Competitive','totalIssue':1},
                         'shippingSpeed':{'issueTitle':'Consider Faster Shipping','totalIssue':0}}}}]})
    c.app.state.walmart_publisher=WalmartPublishingClient(httpx.MockTransport(handler))
    url=f'/api/store-items/{sid}/quality?sku=W%20123&product_type=Music&max_score=70'
    res=c.get(url)
    assert res.status_code == 200 and SECRET not in res.text and TOKEN not in res.text
    page=res.json()
    assert page['total']==1 and not page['cursor'] and page['summary']['overall']==44.7
    assert page['summary']['content']==64.24
    item=page['items'][0]
    assert item['scores']=={'overall':15.5,'content':62,'offer':0,'reviews':None}
    assert [i['field'] for i in item['issues']]==['capacity','价格竞争力']
    assert c.get(url).json()==page and len(seen)==2
    assert c.get(url+'&refresh=true').status_code==200 and len(seen)==4


@pytest.mark.parametrize('fixture', ['offers', 'ca_offers'])
def test_pagination_and_partial_summary(request, fixture):
    c,remote,sid,_=request.getfixturevalue(fixture)
    def handler(req):
        if not req.url.path.startswith(quality.BASE):
            return remote.handler(req)
        if req.url.path.endswith('/score'):
            return httpx.Response(403,text=SECRET)
        assert json.loads(req.content)=={}
        if fixture == 'ca_offers':
            assert 'nextCursor' not in req.url.params
            cursor = req.url.params['offset']
            assert cursor in ('0', '1')
            cursor = cursor == '1'
        else:
            assert 'offset' not in req.url.params
            cursor=req.url.params.get('nextCursor')
            assert cursor in (None, 'A+/==')
        return httpx.Response(200,json={'totalItems':2,'nextCursor':'' if cursor else 'A+/==',
            'payload':[{'sku':'B' if cursor else 'A','qualityScore':{'score':'0','values':[]}}]})
    c.app.state.walmart_publisher=WalmartPublishingClient(httpx.MockTransport(handler))
    url=f'/api/store-items/{sid}/quality'
    first=c.get(url).json()
    assert first['summary_error'] and SECRET not in str(first)
    second=c.get(url,params={'cursor':first['cursor']}).json()
    assert second['items'][0]['sku']=='B' and second['items'][0]['scores']['overall']==0
    assert not second['cursor'] and 'summary_error' not in second


@pytest.mark.parametrize('remaining', [0, 17, 200])
def test_ca_full_page_count_is_not_catalog_total(remaining):
    class Remote:
        marketplace = 'CA'

        def call(self, method, path, *, auth, params, json):
            assert 'nextCursor' not in params
            offset = params['offset']
            assert offset in (0, 200, 400)
            rows = [{'sku': str(i)} for i in range(offset, min(offset + params['limit'], 200 + remaining))]
            return {'payload': rows, 'totalItems': len(rows)}

    def page(cursor):
        return quality.query(Remote(), None, '', '', 100, cursor)

    first = page('')
    assert first['total'] is None and first['cursor'] == '200'
    second = page(first['cursor'])
    assert len(second['items']) == remaining
    last = page(second['cursor']) if remaining == 200 else second
    assert last['total'] == 200 + remaining and not last['cursor']
    with pytest.raises(quality.WalmartError, match='分页位置'):
        page('A+/==')


def test_ca_permission_error_never_falls_back_to_us_or_caches_empty(ca_offers):
    c,remote,sid,_=ca_offers
    attempts = []
    def handler(req):
        assert req.headers['WM_MARKET'] == 'ca'
        if not req.url.path.startswith(quality.BASE):
            return remote.handler(req)
        attempts.append(req.url.path)
        return httpx.Response(403, text=SECRET)
    c.app.state.walmart_publisher = WalmartPublishingClient(httpx.MockTransport(handler))
    for _ in range(2):
        res = c.get(f'/api/store-items/{sid}/quality')
        assert res.status_code == 502 and '权限' in res.text and SECRET not in res.text
    assert attempts == [quality.BASE + '/items'] * 2


@pytest.mark.parametrize('data',[{'payload':{}},{'payload':[{}]},{'errors':[{}],'payload':[]},
    {'payload':[{'sku':'OTHER'}]},{'payload':[{'sku':'A'}],'nextCursor':'same'}])
def test_malformed_or_wrong_result_not_cached_as_empty(data):
    class Remote:
        marketplace = 'US'

        def call(self,*args,**kwargs):
            return data
    with pytest.raises(quality.WalmartError):
        quality.query(Remote(),None,'A','',100,'same')
