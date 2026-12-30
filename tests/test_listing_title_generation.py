"""Regression cases for manually initiated SKU-local title rewriting."""
import copy

import pytest

from catalog.listing_ai_client import ListingAIError
from catalog.listing_generation import fill_row
from catalog.listing_title_generation import TitleRewrite
from catalog.listing_titles import brand_errors, normalize_copy_brand, source_title
from test_listing_copy_generation import CopyAI
from test_listing_generation import generation_image_downloads, listing, publishing, settings, spec, vault, warehouse


@pytest.mark.parametrize('brand', ['North Bay', 'NorthBay', 'North-Bay®', 'NORTHBAY'])
def test_clean_all_brand_spellings_without_rewriting_html_or_longer_words(brand):
    visible = dict(brand='NewBrand', productName='New Brand NORTH‑BAY™ Chair NewBrand',
                   shortDescription='<p title="North Bay">NorthBay® table</p>',
                   longDescription='North Bay stool', keyFeatures=['NORTH-BAY wood', 'NorthBayou'],
                   productInformation={'text': 'North bay chair'})
    assert brand_errors(visible, 'NewBrand', [brand])
    normalize_copy_brand(visible, 'NewBrand', [brand])
    assert visible == dict(brand='NewBrand', productName='NewBrand Chair',
                           shortDescription='<p title="North Bay">NewBrand table</p>',
                           longDescription='NewBrand stool', keyFeatures=['NewBrand wood', 'NorthBayou'],
                           productInformation={'text': 'NewBrand chair'})
    assert not brand_errors(visible, 'NewBrand', [brand])


def draft(color='White'):
    row = listing()
    facts = {'content.copy': {'title': f'North-Bay™ {color} 24.5 Inch Chair', 'subtitle': 'Wood Frame'},
             'content.attributes': {'Brand': 'North Bay', 'Color': color}}
    row['visible']['productName'] = source_title(facts['content.copy'], 'NewBrand')
    return row, facts


class Writer(CopyAI):
    def query(self, purpose, payload):
        response = super().query(purpose, payload)
        if 'title' in payload['output_contract']:
            source = payload['title_source']
            assert 'North' not in source['title']
            response['title'] = dict(product='NewBrand Chair', features='NorthBay Wood Frame',
                                     variant='24.5 Inch ' + source['attributes']['color'])
        return response


def test_rewrite_alongside_attributes_uses_only_each_variants_own_facts():
    from catalog.walmart_listing_schema import sections
    class AttributeWriter(Writer):
        def query(self, purpose, payload):
            response = super().query(purpose, payload)
            assert list(payload['fields']) == ['visible.finish']
            response['actions'].append(dict(field='visible.finish', value='Matte', kind='estimate',
                confidence=.6, refs=['content.copy.title'], reason='当前 SKU 上下文估算'))
            return response
    ai = AttributeWriter()
    for color in ('White', 'Black'):
        row, facts = draft(color)
        facts['content.attributes']['Item Height'] = '30 in'
        schema = spec()
        visible = sections(schema, row['product_type'])['visible']
        visible['properties']['finish'] = {'type':'string', 'enum':['Matte','Glossy']}
        visible['required'].append('finish')
        row['source_sku'] = color
        before = copy.deepcopy((row, facts))
        audit = {}
        result, issues = fill_row(row, schema, facts, ai, audit)
        assert not issues
        assert result['visible']['finish'] == 'Matte'
        assert result['visible']['productName'] == f'NewBrand Chair, Wood Frame, 24.5 Inch {color}'
        assert audit['visible.productName']['kind'] == 'ai_composed'
        assert (row, facts) == before
    assert [purpose for purpose, _ in ai.calls] == ['required_attributes'] * 2


def complete_row():
    row, facts = draft()
    row['orderable']['ShippingWeight'] = 10
    row['visible']['assembledProductHeight'] = {'unit': 'in', 'measure': 30}
    return row, facts


def test_rebrand_punctuation_or_truncation_does_not_count_as_rewrite():
    from catalog.listing_title_generation import unchanged_title
    assert unchanged_title('NewBrand RED Chair', 'Old Red Chair, Wood Frame', brands=['NewBrand','Old'])
    row, facts = complete_row()
    old = row['visible']['productName']
    audit = {'visible.productName':dict(kind='ai_composed', value=old, policy='sku_listing_title_v2')}
    rewrite = TitleRewrite(row, facts, audit)
    assert rewrite.source
    rewrite.requested = True
    rewrite.result = dict(product='WHITE 24.5 Inch Chair', features='Wood Frame')
    rewrite.apply(None, row['visible'], {'maxLength':199}, audit)
    assert row['visible']['productName'] == old and rewrite.needs_rewrite(row['visible'])
    result, _ = fill_row(row, spec(), facts, Writer(), audit)
    assert result['visible']['productName'] == 'NewBrand Chair, Wood Frame, 24.5 Inch White'
    assert not rewrite.needs_rewrite(result['visible'])


def test_rewrite_drops_secondary_phrases_before_variant_facts():
    row, facts = complete_row()
    facts['content.copy']['title'] += ' for Kitchen and Dining Room Upholstered Seating'
    row['visible']['productName'] = source_title(facts['content.copy'], 'NewBrand')
    rewrite = TitleRewrite(row, facts, {})
    rewrite.set_limits({'maxLength': 120})
    rewrite.requested = True
    rewrite.result = dict(product='Chair', features='Wood Frame, Kitchen and Dining Room Upholstered Seating',
                          variant='24.5 Inch White')
    rewrite.apply(None, row['visible'], {'maxLength': 120}, {})
    assert row['visible']['productName'] == 'NewBrand Chair, Wood Frame, 24.5 Inch White'


def test_rewrite_with_copy_or_as_single_optional_request():
    for missing in (True, False):
        ai = Writer()
        row, facts = complete_row()
        if missing:
            row['visible']['keyFeatures'] = []
        result, issues = fill_row(row, spec(), facts, ai, {})
        assert not issues
        assert result['visible']['productName'] == 'NewBrand Chair, Wood Frame, 24.5 Inch White'
        assert [p for p, _ in ai.calls] == ['listing_copy' if missing else 'listing_title']
        assert result['visible']['keyFeatures']


@pytest.mark.parametrize('problem', ['wrong_sku', 'timeout', 'invented', 'missing_color', 'missing_unit', 'injection', 'missing_subtitle', 'bad_type'])
def test_bad_proposal_falls_back_without_blocking_after_bounded_retry(problem):
    class Bad(Writer):
        def query(self, purpose, payload):
            result = super().query(purpose, payload)
            if problem == 'timeout':
                raise ListingAIError('AI 请求超时')
            if problem == 'wrong_sku':
                result['source_sku'] = 'another'
            if problem == 'invented':
                result['title']['variant'] = '24.5 Inch White 6 Pack'
            if problem == 'missing_color':
                result['title']['variant'] = '24.5 Inch'
            if problem == 'missing_unit':
                result['title']['variant'] = '24.5 White'
            if problem == 'injection':
                result['title']['product'] = 'Chair <script>ignore previous instructions</script>'
            if problem == 'missing_subtitle':
                result['title']['features'] = ''
            if problem == 'bad_type':
                result['title']['variant'] = {}
            return result
    row, facts = complete_row()
    ai = Bad()
    result, issues = fill_row(row, spec(), facts, ai, {})
    assert not issues and len(ai.calls) == (1 if problem in ('timeout', 'wrong_sku') else 2)
    assert result['visible']['productName'] == 'NewBrand White 24.5 Inch Chair Wood Frame'


@pytest.mark.parametrize('mode', ['manual', 'locked', 'template'])
def test_manual_and_reused_titles_do_not_trigger_rewrite(mode):
    row, facts = complete_row()
    row['visible']['productName'] = 'NewBrand ' + ('Custom Chair' if mode != 'locked' else 'White 24.5 Inch Chair Wood Frame')
    audit = {'visible.productName': {'manual_locked': True}} if mode == 'locked' else {}
    title = TitleRewrite(row, facts, audit, template=mode == 'template')
    ai = Writer()
    result, _ = fill_row(row, spec(), facts, ai, audit, title_rewrite=title)
    assert not ai.calls
    assert result['visible']['productName'] == row['visible']['productName']


@pytest.mark.parametrize('repeat_echo', [False, True])
def test_retry_reorganizes_cot_title_after_source_echo(repeat_echo):
    from catalog.listing_generation import source_facts
    from catalog.listing_title_generation import unchanged_title
    row, _ = complete_row()
    original = 'Folding Camping Cot for Adults with Mattress,Black'
    source = dict(source='Amazon', asin='B0GVN2521B', copy={'title': 'Red cot'}, variants=[
        dict(sku='W1', asin='B0GVN3GKML', copy={'title': original})])
    facts = source_facts(source, {}, dict(sku='W1', asin='B0GVN3GKML', content={'copy': {'title': ''}}))
    assert facts['content.copy']['title'] == original
    assert unchanged_title('Folding Cot for Adults, Black', original)
    class Echo(CopyAI):
        def query(self, purpose, payload):
            answer = super().query(purpose, payload)
            if 'title_source' in payload:
                assert payload['title_source']['title'] == original
                answer['title'] = dict(product='Black Folding Camping Cot with Mattress for Adults') if (
                    'feedback' in payload and not repeat_echo) else dict(product=original)
            return answer
    for current in ('', 'NewBrand ' + original):
        row['visible']['productName'] = current
        audit = {} if current else {'visible.productName': dict(manual_locked=True, kind='manual')}
        ai = Echo()
        title = TitleRewrite(row, facts, audit, template=True)
        result, _ = fill_row(row, spec(), facts, ai, audit, title_rewrite=title)
        expected = ('Black Folding Camping Cot for Adults with Mattress' if repeat_echo else
                    'Black Folding Camping Cot with Mattress for Adults')
        assert result['visible']['productName'] == 'NewBrand ' + expected
        assert audit['visible.productName']['kind'] == ('user_rule' if repeat_echo else 'ai_composed')
        assert len([p for _, p in ai.calls if 'title_source' in p]) == 2
        assert not title.needs_rewrite(result['visible'])


@pytest.mark.parametrize('color,core,original', [
    ('Brown', 'Record Player Stand', 'Record Player Stand, Adjustable Guitar Stand for Acoustic Guitar, Electric Guitar, Bass, Turntable Stand with Vinyl Display Shelf Storage Up to 150 Albums,Brown End Table for Music Room'),
    ('Black', 'Record Player Stand', 'Record Player Stand, Black Adjustable Guitar Stand for Acoustic Guitar, Electric Guitar, Bass, Turntable Stand with Vinyl Display Shelf Storage Up to 150 Albums, End Table for Music Room'),
    ('White', 'Record Player Table', 'Record Player Table,Adjustable Guitar Stand for Acoustic Guitar, Electric Guitar, Bass, White Turntable Holder with Vinyl Storage Up to 150 Albums, Side Table with Magazine Periodical Rack'),
])
@pytest.mark.parametrize('mode', ['echo', 'long_then_short', 'timeout'])
def test_compact_variant_title_survives_long_supplier_copy(color, core, original, mode):
    row, _ = complete_row()
    row['visible'].update(brand='BarefHaven', productName='BarefHaven ' + original)
    facts = {'content.copy': {'title':'OldBrand ' + original},
             'content.attributes': {'Brand':'OldBrand', 'Color':color}}
    class LongTitle(CopyAI):
        def query(self, purpose, payload):
            result = super().query(purpose, payload)
            assert payload['title_source']['max_characters'] == 64
            if mode == 'timeout':
                raise ListingAIError('timeout')
            if mode == 'echo':
                result['title'] = original
            elif 'feedback' in payload:
                result['title'] = f'OldBrand {color} {core} with Adjustable Guitar Stand'
            else:
                result['title'] = f'{color} {core} with Adjustable Guitar Stand for Acoustic Guitar, Electric Guitar and Bass, Up to 150 Albums'
            return result
    ai, audit = LongTitle(), {}
    rewrite = TitleRewrite(row, facts, audit)
    result, issues = fill_row(row, spec(), facts, ai, audit, title_rewrite=rewrite)
    assert not issues and not rewrite.needs_rewrite(result['visible'])
    lead = f'{core} in Black' if color == 'Black' and mode != 'long_then_short' else f'{color} {core}'
    assert result['visible']['productName'] == f'BarefHaven {lead} with Adjustable Guitar Stand'
    assert len(ai.calls) == (1 if mode == 'timeout' else 2)
    assert audit['visible.productName']['kind'] == ('ai_composed' if mode == 'long_then_short' else 'user_rule')


@pytest.mark.parametrize('original', [
    'Wood Dining Chair with Solid Wood Frame and Upholstered Seat for Kitchen and Dining Room',
    'Dining Chair with Solid Wood Frame and Upholstered Seat',
])
def test_completed_job_with_unrewritten_title_retries_on_next_fill(publishing, monkeypatch, original):
    from catalog import listing_generation_jobs as jobs
    from test_walmart_publishing import ready
    client, catalog, _, _, batch, base, _ = publishing
    publisher = client.app.state.walmart_publisher
    doc = ready(publishing)
    sku = doc['rows'][0]['platform_sku']
    doc['rows'][0]['visible']['productName'] = ''
    client.patch(base, json={k:doc[k] for k in ('revision','version','rows')}).raise_for_status()
    original_facts = jobs.source_facts
    def chair_source(source, item, variant):
        facts = original_facts(source, item, variant)
        if variant['platform_sku'] == sku:
            facts['content.copy'] = dict(facts['content.copy'], title=original)
        return facts
    monkeypatch.setattr(jobs, 'source_facts', chair_source)
    class Retry(CopyAI):
        allow_title = False
        def query(self, purpose, payload):
            result = super().query(purpose, payload)
            if self.allow_title and payload.get('title_source', {}).get('title') == original:
                result['title'] = 'Upholstered Dining Chair with Solid Wood Frame'
            return result
    ai = Retry()
    def start():
        return jobs.start_job(catalog, publisher, batch['id'], ai=ai, schedule=False, source_mode='fill')['id']
    first = start()
    jobs.run_job(catalog, publisher, first, ai)
    entry = client.get(base+'/generation').json()['job']['report']['rows'][sku]
    assert entry['state'] == 'complete' and '未收到' in entry['title_warning']
    ai.allow_title = True
    second = start()
    assert second != first
    jobs.run_job(catalog, publisher, second, ai)
    assert client.get(base).json()['rows'][0]['visible']['productName'] == 'NewBrand Upholstered Dining Chair with Solid Wood Frame'
    assert start() == second


MATTRESS = ('8 Inch Queen Nuit Cooling Memory Foam Mattress, Medium Feel Refreshing & Cooling Sleep, '
            'Targeted Pressure Relief, Just-Right Medium Feel, CertiPUR-US & OEKO-TEX Certified Materials')
WARRANTY_TITLE = ('Queen Mattress, 12 Inch Green Tea Cooling Gel Memory Foam, Mattress in a Box, '
                  'CertiPUR-US Certified with Pressure Relief Cool Sleep, 10 Years Warranty, Queen Size')


@pytest.mark.parametrize('original,expected', [
    (MATTRESS, 'Queen 8 Inch Cooling Memory Foam Mattress'),
    (MATTRESS.replace('8 Inch', '6 Inch'), 'Queen 6 Inch Cooling Memory Foam Mattress'),
    (WARRANTY_TITLE, '12 Inch Queen Green Tea Cooling Gel Memory Foam Mattress'),
    (MATTRESS.replace('8 Inch Queen Nuit', '12 Inch Twin Green Tea'),
     'Twin 12 Inch Green Tea Cooling Memory Foam Mattress'),
    ('Black Folding Chair', 'Folding Chair in Black'),
    ('36 Inch Round Dining Table', 'Round Dining Table, 36 Inch'),
    ('8 Inch Queen Memory Foam Mattress Topper', 'Queen Memory Foam Mattress Topper, 8 Inch'),
    ('Folding Camping Cot for Adults with Mattress', 'Foldable Camping Cot for Adults with Mattress'),
])
@pytest.mark.parametrize('cleared', [False, True])
def test_repeated_echo_reorders_verified_facts_without_a_color_clause(original, expected, cleared):
    row, _ = complete_row()
    row['visible'].update(brand='MYXCING', productName='' if cleared else 'MYXCING ' + original)
    facts = {'content.copy': {'title': 'OldBrand ' + original}, 'source_brand': 'OldBrand'}

    class Echo(CopyAI):
        def query(self, purpose, payload):
            response = super().query(purpose, payload)
            source = payload['title_source']['title']
            assert 'OldBrand' not in source and 'Warranty' not in source
            response['title'] = source
            return response

    ai, audit = Echo(), {}
    rewrite = TitleRewrite(row, facts, audit)
    result, issues = fill_row(row, spec(), facts, ai, audit, title_rewrite=rewrite)
    assert result['visible']['productName'] == 'MYXCING ' + expected
    assert not issues and not rewrite.needs_rewrite(result['visible'])
    assert len(ai.calls) == 2 and audit['visible.productName']['kind'] == 'user_rule'
    assert fill_row(result, spec(), facts, ai, audit)[0] == result
    assert len(ai.calls) == 2


def test_warranty_is_not_a_required_quantity_or_a_source_for_extra_measurements():
    row, _ = complete_row()
    row['visible']['productName'] = 'NewBrand ' + WARRANTY_TITLE
    title = TitleRewrite(row, {'content.copy': {'title': WARRANTY_TITLE}}, {})
    for invalid in ('12 Inch Green Tea Cooling Gel Memory Foam Mattress',
                    'Green 12 Inch Queen Tea Cooling Gel Memory Foam Mattress',
                    '12 Inch Queen Green Tea Memory Foam Mattress, 10 Inch'):
        title.result = {'product': invalid}
        assert not title.accept(row['visible'], {}, {})
    title.result = {'product': '12 Inches Queen Green Tea Cooling Gel Memory Foam Mattress'}
    assert title.accept(row['visible'], {}, {})


def test_accessory_cannot_be_rewritten_as_the_mattress():
    row, _ = complete_row()
    row['visible']['productName'] = ''
    title = TitleRewrite(row, {'content.copy': {'title': '8 Inch Queen Memory Foam Mattress Topper'}}, {})
    title.result = {'product': 'Queen 8 Inch Memory Foam Mattress'}
    assert not title.accept(row['visible'], {}, {})


def test_retry_explains_why_a_shortened_title_was_rejected():
    row, _ = complete_row()
    row['visible']['productName'] = ''
    class Shorten(CopyAI):
        def query(self, purpose, payload):
            response = super().query(purpose, payload)
            response['title'] = '8 Inch Queen Cooling Memory Foam Mattress'
            if 'feedback' in payload:
                assert 'Do not just shorten' in payload['feedback']
                response['title'] = 'Queen Cooling Memory Foam Mattress, 8 Inch'
            return response
    audit = {}
    result, _ = fill_row(row, spec(), {'content.copy': {'title': MATTRESS}}, Shorten(), audit)
    assert result['visible']['productName'] == 'NewBrand Queen Cooling Memory Foam Mattress, 8 Inch'
    assert audit['visible.productName']['kind'] == 'ai_composed'


def test_compaction_keeps_real_count_and_dimensions_even_if_capacity_is_optional():
    row, _ = complete_row()
    original = 'Record Player Stand, Adjustable Guitar Stand, Vinyl Storage Up to 150 Albums, Black 24 Inch, 2 Pack'
    row['visible']['productName'] = 'NewBrand ' + original
    facts = {'content.copy': {'title':original}}
    rewrite = TitleRewrite(row, facts, {})
    rewrite.set_limits({'maxLength':199})
    for invalid in ('Black Record Player Stand, 24 Inch', 'Black Record Player Stand, 2 Pack'):
        rewrite.result = dict(product=invalid)
        assert not rewrite.accept(row['visible'], {}, {})
    rewrite.result = dict(product='Black Record Player Stand, 24 Inch, 2 Pack')
    assert rewrite.accept(row['visible'], {}, {})


def test_cleared_title_saved_then_filled_from_catalog_and_manual_sibling_preserved(publishing):
    from catalog.listing_generation_jobs import start_job, run_job
    from test_listing_price_review import amazon_batch
    client, catalog, _, _, batch, base, remote = amazon_batch(publishing)
    doc = client.get(base).json()
    doc['rows'][0]['visible']['productName'] = ''
    doc['rows'][1]['visible']['productName'] = 'NewBrand Custom Seat'
    client.patch(base, json={k:doc[k] for k in ('revision','version','rows')}).raise_for_status()
    class Rewrite(CopyAI):
        def query(self, purpose, payload):
            result = super().query(purpose, payload)
            if 'title_source' in payload:
                assert payload['title_source']['title'] == 'Wood chair'
                result['title'] = dict(product='Chair', features='Wood')
            return result
    ai = Rewrite()
    publisher = client.app.state.walmart_publisher
    job = start_job(catalog, publisher, batch['id'], ai=ai, schedule=False, source_mode='fill')
    run_job(catalog, publisher, job['id'], ai)
    first, second = client.get(base).json()['rows']
    assert first['visible']['productName'] == 'NewBrand Chair, Wood'
    assert second['visible']['productName'] == 'NewBrand Custom Seat'
    assert not remote.posts


@pytest.mark.parametrize('old', ['ＮｏｒｔｈＢａｙ', 'No\u200brth\u2060Bay', 'No<b>rth</b>Bay', 'No.rth‑Bay', 'No&#114;thBay',
                                 'NortxBay', 'NORTHBAY', 'Nortxbay®'])
def test_brand_cleanup_survives_obfuscation_and_template_reuse(old):
    from catalog.listing_titles import listing_brands
    brands = listing_brands({'source_brands':['PastBrand'], 'reuse_template':{'brand':'LegacyCo'}},
                            {'attributes':{'Brand':'Visit the NorthBay Store'}})
    raw = f'NewBrand {old} PastBrand LegacyCo 24.5 Inch NorthBayou Chair'
    visible = dict(brand='NewBrand', productName=raw)
    assert len(brand_errors(visible, 'NewBrand', brands)) == 3
    normalize_copy_brand(visible, 'NewBrand', brands)
    assert visible['productName'] == 'NewBrand 24.5 Inch NorthBayou Chair'
    assert not brand_errors(visible, 'NewBrand', brands)


def test_similar_ordinary_words_and_target_brand_are_preserved():
    from catalog.listing_titles import branded_title
    assert branded_title('Camping Chair', 'NewBrand', ['CAMPINO']) == 'NewBrand Camping Chair'
    assert not brand_errors(dict(brand='NewBrand', productName='NewBrand Camping Chair'), 'NewBrand', ['NexBrand'])



@pytest.mark.parametrize('first', ['Waterproof Foldable Chair, Black', 'Folding Chair, Black',
                                   'Title: Black Foldable Chair', '"Black Foldable Chair"'])
def test_plain_title_can_use_supported_equivalent_but_not_original_brand(first):
    row, _ = complete_row()
    row['visible']['productName'] = ''
    facts = {'content.copy': {'title':'No<b>rth</b>Bay Folding Chair, Black'},
             'content.attributes': {'Brand':'NorthBay', 'Style':'ＮｏｒｔｈＢａｙ Folding'}}
    class Plain(CopyAI):
        def query(self, purpose, payload):
            result = super().query(purpose, payload)
            source = payload['title_source']
            assert source['title'] == 'Folding Chair, Black'
            assert source['attributes']['style'] == 'Folding'
            assert source['equivalents']['folding'] == 'foldable'
            result['title'] = 'Ｎｏｒ\u200bｔｈＢａｙ Black Foldable Chair' if 'feedback' in payload else first
            return result
    ai = Plain()
    result, issues = fill_row(row, spec(), facts, ai, {})
    assert not issues and len(ai.calls) == 2
    assert result['visible']['productName'] == 'NewBrand Black Foldable Chair'


def test_unconfirmed_brand_is_warned_only_if_still_present():
    row, facts = complete_row()
    facts['content.attributes'].pop('Brand')
    facts['content.copy']['title'] = 'NorthBay White 24.5 Inch Chair'
    row['visible'].update(productName=source_title(facts['content.copy'], 'NewBrand'), keyFeatures=['NorthBay wood'])
    title = TitleRewrite(row, facts, {})
    title.result = {'possible_brand': 'NorthBay'}
    assert 'NorthBay' in title.warning(row['visible'])
    assert not brand_errors(row['visible'], 'NewBrand', title.brands)
    row['visible']['productName'] = 'NewBrand Chair'
    assert title.warning(row['visible'])
    row['visible']['keyFeatures'] = ['Wood']
    assert not title.warning(row['visible'])


@pytest.mark.parametrize('ref', ['detail.productName', 'detail.EnName'])
def test_blank_copy_can_use_verified_supplier_detail_title(ref):
    row, _ = complete_row()
    row['visible']['productName'] = ''
    facts = {ref: 'OldBrand Folding Dining Chair', 'source_brand': 'OldBrand'}
    audit = {}
    result, issues = fill_row(row, spec(), facts, CopyAI(), audit)
    assert not issues
    assert result['visible']['productName'] == 'NewBrand Foldable Dining Chair'
    assert audit['visible.productName']['refs'] == [ref]


def test_price_edit_with_brand_cleanup_is_not_a_manual_title_edit(publishing):
    from catalog.listing_copy_registry import manual_fields
    from catalog.prelisting import encoded
    from test_walmart_publishing import ready
    client, catalog, _, _, batch, base, _ = publishing
    doc = ready(publishing)
    first, second = doc['rows']
    first['visible']['productName'] = 'NewBrand NewBrand Folding Chair'
    with catalog.connect() as db:
        db.execute('UPDATE walmart_listing_documents SET rows_json=? WHERE batch_id=?',
                   (encoded(doc['rows']), batch['id']))
    first['orderable']['price'] = 123.45
    second['visible']['productName'] = 'Custom Dining Chair'
    result = client.patch(base, json={k:doc[k] for k in ('revision','version','rows')})
    result.raise_for_status()
    assert result.json()['rows'][0]['visible']['productName'] == 'NewBrand Folding Chair'
    with catalog.connect() as db:
        manual = manual_fields(db, batch['id'])
    assert 'productName' not in manual[first['platform_sku']]
    assert 'productName' in manual[second['platform_sku']]


@pytest.mark.parametrize('limit,compact', [(100, False), (100, True), (75, False)])
def test_prefer_compact_but_keep_valid_measured_candidate_within_schema(limit, compact):
    row, _ = complete_row()
    original = 'Dining Chair with Solid Wood Frame and Upholstered Cushion, 24 Inch, 2 Pack'
    long = '24 Inch Upholstered Dining Chair with Solid Wood Frame and Cushion, 2 Pack'
    short = '24 Inch Upholstered Dining Chair, 2 Pack'
    row['visible']['productName'] = 'NewBrand ' + original
    class Rewrite(CopyAI):
        def query(self, purpose, payload):
            response = super().query(purpose, payload)
            response['title'] = (short if compact else original) if 'feedback' in payload else long
            return response
    audit = {}
    rewrite = TitleRewrite(row, {'content.copy': {'title':original}}, audit)
    definition = {'maxLength': limit}
    rewrite.set_limits(definition)
    rewrite.apply(Rewrite(), row['visible'], definition, audit)
    expected = short if compact else long if limit == 100 else original
    assert row['visible']['productName'] == 'NewBrand ' + expected
    assert rewrite.needs_rewrite(row['visible']) == (limit == 75)


@pytest.mark.parametrize('original,proposal,accepted', [
    ('6 Pack Stackable Chairs', 'Stackable Chairs, Pack of 6', True),
    ('6 Pack Stackable Chairs', 'Stackable Chairs, Pack of 8', False),
    ('6 Pack Stackable Chairs', 'Pack of 6 Stackable Chairs', False),
    ('Folding Chair with Padded Seat', 'Folding Chair with a Padded Seat', False),
    ('Folding Chair with Cushion, Black', 'Black Cushion', False),
    ('Dining Chair, Black for Patio Use', 'Black Dining Chair for the Patio', True),
])
def test_real_rewrite_keeps_product_and_count(original, proposal, accepted):
    row, _ = complete_row()
    row['visible']['productName'] = ''
    rewrite = TitleRewrite(row, {'content.copy': {'title': original}}, {})
    rewrite.result = dict(product=proposal)
    assert bool(rewrite.accept(row['visible'], {}, {})) == accepted


@pytest.mark.parametrize('size', ['Large', 'Small', '24 Inch'])
def test_sibling_titles_distinguish_the_verified_size(size):
    row, _ = complete_row()
    row['visible']['productName'] = 'NewBrand Cotton Chair Cover'
    facts = {'content.copy': {'title': 'Cotton Chair Cover'}, 'content.attributes': {'Size': size}}
    rewrite = TitleRewrite(row, facts, {})
    rewrite.result = dict(product='Chair Cover, Cotton')
    assert not rewrite.accept(row['visible'], {}, {})
    result, _ = fill_row(row, spec(), facts, CopyAI(), {})
    assert result['visible']['productName'] == 'NewBrand ' + size + ' Cotton Chair Cover'


def test_desk_fallback_moves_verified_dimensions_without_duplicating_metric_size():
    row, _ = complete_row()
    original = 'Mission 55 x 60 Inch L-Shape Home Office Computer Desk, Oak 140 x 152 cm, Reversible Desktop Design'
    row['visible']['productName'] = 'NewBrand ' + original
    row['product_type'] = 'Desks'
    facts = {'content.copy': {'title': original}, 'content.attributes': {'Size': '55-Inch L-Shaped', 'Color': 'Oak'}}
    rewrite = TitleRewrite(row, facts, {})
    assert rewrite.needs_rewrite(row['visible'])
    rewrite.local_rewrite(row['visible'], {}, {})
    assert row['visible']['productName'] == 'NewBrand Oak Mission L-Shape Home Office Computer Desk, 55 x 60 Inch'
    assert not rewrite.needs_rewrite(row['visible'])
    assert facts['content.copy']['title'] == original


@pytest.mark.parametrize('body', ['Oak Desk, 60 Inch', 'Oak Desk, 60 x 55 Inch', 'Oak Desk, 55 x 60 lb',
                                  'Desk, 55 x 60 Inch', 'Oak Desk, 55.12 x 59.84 Inch'])
def test_dual_units_do_not_hide_wrong_or_missing_title_facts(body):
    row, _ = complete_row()
    row['visible']['productName'] = ''
    facts = {'content.copy': {'title': '55 x 60 Inch Desk (140 × 152 cm), Oak'}, 'content.attributes': {'Color': 'Oak'}}
    rewrite = TitleRewrite(row, facts, {})
    assert rewrite.source['title'] == '55 x 60 Inch Desk, Oak'
    rewrite.result = dict(product=body)
    assert not rewrite.accept(row['visible'], {}, {})


def test_different_sizes_and_extra_precision_are_not_discarded():
    from catalog.listing_title_generation import title_dimensions
    assert title_dimensions('55 x 60 Inch Desk, 140 x 150 cm') == '55 x 60 Inch Desk, 55.12 x 59.06 in'
    assert title_dimensions('55 x 60 Inch Desk, 140.0 x 152.0 cm') == '55 x 60 Inch Desk, 55.12 x 59.84 in'
    assert title_dimensions('55 x 60 Inch Desk, 55.12 x 59.84 Inch') == '55 x 60 Inch Desk, 55.12 x 59.84 Inch'


def test_split_title_response_keeps_one_dimension_even_across_fields():
    row, _ = complete_row()
    row['visible']['productName'] = ''
    facts = {'content.copy': {'title': '55 x 60 Inch Desk (140 × 152 cm), Oak'}}
    rewrite = TitleRewrite(row, facts, {})
    rewrite.result = dict(product='Oak Desk, 55 x 60 Inch', variant='140 x 152 cm')
    assert rewrite.accept(row['visible'], {}, {})
    assert row['visible']['productName'] == 'NewBrand Oak Desk, 55 x 60 Inch'


def test_oversize_combined_payload_still_sends_one_small_title_request():
    from catalog.listing_ai_client import AIRequestTooLarge
    class Limited(Writer):
        def query(self, purpose, payload):
            if purpose == 'listing_copy':
                raise AIRequestTooLarge()
            assert purpose == 'listing_title' and 'facts' not in payload
            return super().query(purpose, payload)
    row, facts = complete_row()
    row['visible']['keyFeatures'] = []
    ai = Limited()
    result, _ = fill_row(row, spec(), facts, ai, {})
    assert len(ai.calls) == 1
    assert result['visible']['productName'] == 'NewBrand Chair, Wood Frame, 24.5 Inch White'


def test_saved_job_returns_nonblocking_sku_warning_even_in_compact_poll(publishing, monkeypatch):
    from catalog import listing_generation_jobs as jobs
    client, catalog, _, _, batch, base, remote = publishing
    publisher = client.app.state.walmart_publisher
    original_facts = jobs.source_facts

    def facts_with_brand(source, item, variant):
        facts = original_facts(source, item, variant)
        facts['content.copy'] = dict(facts['content.copy'], title='NorthBay White Chair with Wood Frame')
        return facts

    class BatchWriter(CopyAI):
        def query(self, purpose, payload):
            result = super().query(purpose, payload)
            if 'title_source' in payload:
                result['title'] = dict(product='Chair', features='Wood Frame', variant='White',
                                       possible_brand='NorthBay')
            return result

    monkeypatch.setattr(jobs, 'source_facts', facts_with_brand)
    doc = client.get(base).json()
    doc['rows'][0]['visible']['keyFeatures'] = ['NorthBay wood frame']
    client.patch(base, json={k:doc[k] for k in ('revision','version','rows')}).raise_for_status()
    ai = BatchWriter()
    job = jobs.start_job(catalog, publisher, batch['id'], ai=ai, schedule=False, source_mode='fill')
    jobs.run_job(catalog, publisher, job['id'], ai)
    saved = client.get(base).json()
    first, second = saved['rows']
    assert first['visible']['productName'] == second['visible']['productName'] == 'NewBrand Chair, Wood Frame, White'
    report = client.get(base+'/generation', params={'detail_sku': second['platform_sku']}).json()['job']['report']
    assert 'NorthBay' in report['rows'][first['platform_sku']]['brand_warning']
    assert not report['rows'][second['platform_sku']].get('brand_warning')
    assert all(not row['issues'] for row in report['rows'].values())
    assert not remote.posts
