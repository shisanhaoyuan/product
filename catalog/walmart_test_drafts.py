"""Local listing specifications for unbound stores on staging."""
import os
from functools import lru_cache

PRODUCT_TYPE = 'General Merchandise'
NODE = 'staging-draft'
PARTNER = 'staging:listing-draft'


def available(account):
    return os.environ.get('CATALOG_ENVIRONMENT') == 'staging' and not (
        account and account['status'] == 'verified' and account['encrypted_credentials']
    )


@lru_cache(maxsize=128)
def specification(product_type):
    text = {'type': 'string', 'minLength': 1}
    texts = {'type': 'array', 'items': text, 'minItems': 1}
    visible = {
        'productName': {**text, 'maxLength': 200},
        'brand': text,
        'shortDescription': text,
        'keyFeatures': texts,
        'mainImageUrl': text,
        'productSecondaryImageURL': texts,
        'color': text,
        'material': texts,
        'variantAttributeNames': {'type': 'array', 'items': {'enum': ['color']}},
        'variantGroupId': text,
        'isPrimaryVariant': {'type': 'string', 'enum': ['Yes', 'No']},
    }
    orderable = {'price': {'type': 'number', 'exclusiveMinimum': 0}}
    item = {
        'Orderable': {'type': 'object', 'properties': orderable, 'required': ['price']},
        'Visible': {'type': 'object', 'properties': {
            product_type: {'type': 'object', 'properties': visible, 'required': [
                'productName', 'brand', 'shortDescription', 'keyFeatures', 'mainImageUrl',
            ]},
        }, 'required': [product_type]},
    }
    return {'type': 'object', 'properties': {
        'MPItem': {'type': 'array', 'items': {'type': 'object', 'properties': item}},
    }}
