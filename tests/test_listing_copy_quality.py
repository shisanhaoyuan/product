"""Exercise the explicit fill path using only local SKU evidence and fake AI responses."""
import copy

import pytest

from catalog.listing_ai_client import ListingAIError
from catalog.listing_generation import fill_row
from catalog.listing_title_generation import TitleRewrite
from catalog.walmart_listing_schema import sections
from test_listing_copy_generation import CopyAI, DESCRIPTION, FEATURES, empty_copy
from test_listing_generation import listing, spec, PT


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
