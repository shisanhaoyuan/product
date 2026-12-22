"""Exercise the explicit fill path using only local SKU evidence and fake AI responses."""
import copy

import pytest

from catalog.listing_ai_client import ListingAIError
from catalog.listing_content import normalize
from catalog.listing_generation import fill_row
from catalog.listing_title_generation import TitleRewrite
from catalog.walmart_listing_schema import feed_item, sections
from test_listing_copy_generation import CopyAI, DESCRIPTION, FEATURES, empty_copy
from test_listing_generation import listing, spec, PT


@pytest.mark.parametrize('title,attrs,expected', [
    ('Storage Bins, 6-Pack', {}, 6),
    ('Pack of 3 Storage Bins', {'Size': '12 in'}, 3),
    ('Storage Bins', {'Units Per Pack': '2 pieces'}, 2),
    ('Storage Bins 3 Pack', {'Count Per Pack': '2'}, None),
    ('5 Tier Shelf, 24 Inch', {'Item Package Quantity':'1', 'Number of Shelves': '5'}, None),
    ('2 Pack of 6 Storage Bins', {}, None),
])
def test_pack_size_requires_unambiguous_evidence(title, attrs, expected):
    row, schema = listing(), spec()
    sections(schema, PT)['visible']['properties']['countPerPack'] = {'type':'integer', 'minimum':1}
    facts = {'content.copy':{'title': title}, 'content.attributes': attrs}
    audit = {}
    filled, _ = fill_row(row, schema, facts, CopyAI(), audit)
    assert filled['visible'].get('countPerPack') == expected
    if expected:
        assert audit['visible.countPerPack']['refs']


@pytest.mark.parametrize('timeout', [False, True])
def test_keyword_stuffed_missing_description_has_one_targeted_rewrite(timeout):
    class Writer(CopyAI):
        def query(self, purpose, payload):
            result = super().query(purpose, payload)
            if purpose == 'listing_copy' and not payload['feedback']:
                result['copy']['shortDescription']['value'] = (
                    'Dining chair with casters, dining chair for meals, dining chair in beige.')
            elif purpose == 'listing_copy' and timeout:
                raise ListingAIError('连接超时')
            return result
    row, schema = empty_copy()
    ai = Writer()
    filled, errors = fill_row(row, schema, {'content.copy':{'title':'Beige Dining Chair with Casters'}}, ai, {})
    assert not errors
    assert ('chair for meals' if timeout else 'coordinated beige') in filled['visible']['shortDescription']
    calls = [p for purpose,p in ai.calls if purpose == 'listing_copy']
    assert len(calls) == 2 and '关键词重复' in calls[-1]['feedback'][0]['message']


def test_required_long_description_is_composed_separately_and_manual_text_is_preserved():
    class Writer(CopyAI):
        def query(self, purpose, payload):
            result = super().query(purpose, payload)
            if purpose == 'listing_copy' and 'longDescription' in result['copy']:
                result['copy']['longDescription']['value'] = 'The beige seat rests on casters for moving between tables.'
            return result
    row, schema = empty_copy()
    shape = sections(schema, PT)['visible']
    shape['properties']['longDescription'] = {'type':'string', 'minLength': 10}
    shape['required'].append('longDescription')
    facts = {'content.copy':{'title':'Beige Dining Chair with Casters'}}
    filled, errors = fill_row(row, schema, facts, Writer(), {})
    assert not errors
    assert filled['visible']['longDescription'] == (
        '<p><strong>Features:</strong></p>\n'
        '<p>1. The beige seat rests on casters for moving between tables.</p>')
    assert 'between tables' not in filled['visible']['shortDescription']
    row['visible']['longDescription'] = 'Handwritten description.'
    result, _ = fill_row(row, schema, facts, Writer(), {'visible.longDescription':{'manual_locked': True}})
    assert result['visible']['longDescription'] == 'Handwritten description.'


def test_copy_layout_survives_retry_save_refill_and_both_feed_formats():
    from catalog.walmart_canada import import_specs
    from test_walmart_canada_publishing import canadian_spec

    class Writer(CopyAI):
        def query(self, purpose, payload):
            result = super().query(purpose, payload)
            if purpose == 'listing_copy':
                result['copy']['shortDescription']['value'] = (
                    '<p><strong>Features:</strong></p><p>1. 1. The seat has a linen cover.</p>'
                    '<p>2. Its beige finish complements the dining area.</p>'
                    '<p>Product Information:</p><p>1. Material: Linen</p>'
                    if payload['feedback'] else 'Dining chair, dining chair, dining chair.')
            return result

    row, schema = empty_copy()
    facts = {'content.copy': {'title': 'Beige Linen Dining Chair with Casters'},
             'content.attributes': {'Width': '50.8 cm', 'Material': 'Linen'}}
    expected = ('<p><strong>Features:</strong></p>\n'
                '<p>1. The seat has a linen cover.</p>\n'
                '<p>2. Its beige finish complements the dining area.</p>\n'
                '<p><strong>Product Information:</strong></p>\n'
                '<p>1. Material: Linen</p>\n<p>2. Width: 20 in</p>')
    audit, ai = {}, Writer()
    filled, errors = fill_row(row, schema, facts, ai, audit)
    assert not errors and filled['visible']['shortDescription'] == expected
    normalize(filled['visible'])
    again, errors = fill_row(filled, schema, facts, ai, audit)
    assert not errors and again['visible']['shortDescription'] == expected
    assert len([p for purpose, p in ai.calls if purpose == 'listing_copy']) == 2
    us, _ = feed_item(again, schema, '5.0', '')
    assert us['Visible'][PT]['shortDescription'] == expected
    assert us['Visible'][PT]['keyFeatures'] == FEATURES
    ca = import_specs(canadian_spec())
    item, _ = feed_item(again, ca['specs'][PT], ca['version'], '')
    assert item['Orderable']['shortDescription']['en'] == expected
    assert [v['en'] for v in item['Orderable']['keyFeatures']] == FEATURES


def supplier():
    row, schema = empty_copy()
    original = {'title': 'Beige Linen Armless Dining Chair with Casters',
                'description': 'A beige chair.', 'features': ['Linen']}
    row['visible'].update(productName='NewBrand '+original['title'],
                          shortDescription=original['description'], keyFeatures=['Linen'])
    return row, schema, {'content.copy': original, 'content.attributes': {'Material': 'Linen'}}


def test_improves_weak_seeded_prose_and_keeps_generated_result_across_fills():
    row, schema, facts = supplier()
    props = sections(schema, PT)['visible']['properties']
    props['keyFeatures'].update(maxItems=4)
    props['keyFeatures']['items']['maxLength'] = 55
    props['productName']['maxLength'] = 60
    before = copy.deepcopy((row, facts))
    audit, ai = {}, CopyAI()
    result, errors = fill_row(row, schema, facts, ai, audit)
    assert not errors
    assert result['visible']['keyFeatures'] == FEATURES
    assert 'coordinated beige' in result['visible']['shortDescription']
    assert 'Material: Linen' in result['visible']['shortDescription']
    assert audit['visible.shortDescription']['kind'] == 'ai_composed'
    assert (row, facts) == before
    title = next(p['title_source'] for _, p in ai.calls if 'title_source' in p)
    assert title['target_body_characters'] == [41, 51] and title['max_characters'] == 51
    call = next(p for purpose,p in ai.calls if purpose == 'listing_copy')
    assert call['writing_targets'] == dict(feature_count=[4,4], feature_characters=55, description_words=150)
    assert fill_row(result, schema, facts, ai, audit)[0] == result
    assert len([1 for purpose,_ in ai.calls if purpose == 'listing_copy']) == 1


@pytest.mark.parametrize('mode', ['manual', 'template', 'locked'])
def test_preserves_nonempty_reviewed_or_template_prose(mode):
    row, schema, facts = supplier()
    if mode == 'manual':
        row['visible'].update(shortDescription='Operator introduction.', keyFeatures=['Operator point.'])
    audit = {'visible.'+k: {'manual_locked': True} for k in ('shortDescription', 'keyFeatures')} if mode == 'locked' else {}
    ai = CopyAI()
    title = TitleRewrite(row, facts, audit, template=mode == 'template')
    result,_ = fill_row(row, schema, facts, ai, audit, title_rewrite=title)
    assert result['visible']['shortDescription'] == row['visible']['shortDescription']
    assert result['visible']['keyFeatures'] == row['visible']['keyFeatures']
    assert not any(p == 'listing_copy' for p,_ in ai.calls)


@pytest.mark.parametrize('bad', ['Best Seller!!!', 'Supports 500 lbs.', 'Insulates for 24 hours.', 'timeout'])
def test_unusable_optional_rewrite_preserves_source_without_retry_or_blocking(bad):
    class Writer(CopyAI):
        def query(self, purpose, payload):
            result = super().query(purpose, payload)
            if purpose == 'listing_copy':
                if bad == 'timeout':
                    raise ListingAIError('连接超时')
                result['copy']['keyFeatures']['value'] = [*FEATURES, bad]
            return result
    row, schema, facts = supplier()
    sections(schema,PT)['visible']['properties']['keyFeatures']['minItems'] = 1
    ai = Writer()
    result, errors = fill_row(row,schema,facts,ai,{})
    assert not errors and result['visible']['keyFeatures'] == ['Linen']
    assert 'A beige chair.' in result['visible']['shortDescription']
    assert len([1 for purpose,_ in ai.calls if purpose == 'listing_copy']) == 1


def test_missing_copy_retries_unverified_dimension_then_accepts_equivalent_inches():
    class Writer(CopyAI):
        def query(self, purpose, payload):
            result = super().query(purpose, payload)
            if purpose == 'listing_copy':
                if payload['feedback']:
                    assert '99 in' in payload['feedback'][0]['message']
                size = '20 in' if payload['feedback'] else '99 in'
                result['copy']['shortDescription']['value'] = DESCRIPTION + f'<p>Seat width is {size}.</p>'
            return result
    row,schema = empty_copy()
    _,_,facts = supplier()
    facts['content.copy'] = {'title':facts['content.copy']['title']}
    facts['content.attributes']['Seat Width'] = '50.8 cm'
    result, errors = fill_row(row, schema, facts, Writer(), {})
    assert not errors and '20 in' in result['visible']['shortDescription']


def test_recommended_fields_are_schema_scoped_and_cannot_trigger_new_requirements():
    row, schema = listing(), spec()
    visible = sections(schema, PT)['visible']
    visible['properties'].update(material={'type':'array','items':{'enum':['Linen','Wood']}},
        countPerPack={'type':'integer'}, colorCategory={'type':'array','items':{'enum':['Red','White']}},
        style={'type':'string'}, gender={'enum':['Unisex']}, finish={'type':'string'},
        assembledProductWidth=visible['properties']['assembledProductHeight'])
    visible['dependencies'] = {'finish': ['finishDetails']}
    row['visible']['style'] = 'Manual style'
    facts = {'content.copy':{'title':'Chair'}, 'content.attributes':{
        'Material':'Linen', 'Color':'Red & White', 'Count Per Pack':'2', 'Style':'Modern',
        'Finish':'Matte', 'Item Width':'50.8 cm', 'Gender':'Unknown', 'Theme':'Modern'}}
    audit, ai = {}, CopyAI()
    result, errors = fill_row(row, schema, facts, ai, audit)
    assert not errors
    v = result['visible']
    assert v['material'] == ['Linen'] and v['countPerPack'] == 2
    assert v['colorCategory'] == ['Red','White'] and v['style'] == 'Manual style'
    assert v['assembledProductWidth'] == {'measure':20,'unit':'in'}
    assert not {'finish','theme','gender'} & v.keys()
    assert audit['visible.countPerPack']['kind'] == 'source'
    assert not any('visible.finish' in p['fields'] for _,p in ai.calls)
