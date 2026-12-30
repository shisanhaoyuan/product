"""Validate the complete, server-fetched MP_ITEM schema, including conditionals."""
import copy
import hashlib
import hmac
import html
import ipaddress
import os
import re
from decimal import Decimal
from urllib.parse import urlparse

from jsonschema import Draft7Validator, FormatChecker, validators, ValidationError
from referencing import Registry
from referencing.exceptions import NoSuchResource

from .credential_vault import read_key
from .listing_numbers import normalize_numbers
from .prelisting import fingerprint
from .walmart_client import WalmartError

# Official recommended MP_ITEM version, checked 2026-11-16. No guessed fallback.
DEFAULT_VERSION = '5.0.20260829-12_49_39-api'
LABELS = {
    'productName': '商品标题', 'brand': '品牌', 'shortDescription': '商品描述',
    'keyFeatures': '商品卖点', 'mainImageUrl': '主图', 'productSecondaryImageURL': '附图',
    'ShippingWeight': '运输重量（磅）', 'price': '售价', 'msrp': '建议零售价',
    'sku': '店铺 SKU', 'identification':'商品编码', 'productIdentifiers': '商品编码', 'productIdType': '编码类型', 'productId': '商品编码',
    'isProp65WarningRequired': '是否需要加州 65 号警告', 'has_written_warranty': '是否提供书面保修',
    'assembledProductLength': '组装后长度', 'assembledProductDepth': '组装后深度',
    'assembledProductHeight': '组装后高度', 'assembledProductWidth': '组装后宽度',
    'assembledProductWeight': '组装后重量', 'netContent': '净含量',
    'productNetContentMeasure': '数值', 'productNetContentUnit': '单位', 'measure': '数值', 'unit': '单位',
    'country_of_origin_substantial_transformation': '原产国（实质性转变）',
    'countryOfOriginSubstantialTransformation': '原产国（实质性转变）',
    'productTaxCode': '商品税码', 'countryOfOriginAssembly': '原产国',
    'manufacturerPartNumber': '制造商零件编号', 'smallPartsWarningCode': '小零件警告',
    'color': '颜色', 'size': '尺寸', 'material': '材质', 'condition': '商品状况',
    'countPerPack': '每包数量', 'multipackQuantity': '组合包装数量', 'MustShipAlone': '是否必须单独运输',
    'fulfillmentLagTime': '备货天数', 'specProductType': '沃尔玛商品类型',
    'ageGroup':'适用年龄', 'colorCategory':'颜色分类','isAssemblyRequired':'是否需要组装',
    'seat_depth':'座深','smallPartsWarnings':'小零件警告','sofa_and_loveseat_design':'沙发款式',
    'upholstered':'是否软包','condition_notes':'成色说明','fulfillmentCenterID':'发货仓',
    'assemblyInstructions':'组装说明','suggested_number_of_people_for_assembly':'建议组装人数',
    'prop65WarningText':'加州 65 号警告内容','longDescription':'详细描述',
    'country_of_origin_textiles':'纺织品产地','countryOfOriginTextiles':'纺织品产地',
    'stateChemicalDisclosure':'州化学品披露','isFragile':'是否易碎',
    'hasNRTLListingCertification':'是否有 NRTL 认证','adjustableHeight':'是否可调高度',
    'seat_back_cushion_style':'靠背软垫款式','bedSize':'床尺寸',
    'recommendedLocations':'建议使用场所',
    'accessoriesIncluded':'包括配件', 'activity':'活动风格', 'features':'附加功能',
    'arm_height':'扶手高度', 'arm_style':'扶手款式', 'assembledProductWeight':'组装后重量',
    'assemblyInstructions':'组装说明',
    'certification_type':'认证类型', 'character':'角色', 'character_group':'角色组',
    'children_product_certificate_document_reference_id':'儿童产品证书文档参考 ID',
    'children_product_test_report_document_reference_id':'儿童产品测试报告文档参考 ID',
    'general_certificate_of_conformity_document_reference_id':'一般合格证书文档参考 ID',
    'cleaningCareAndMaintenance':'清洁与保养', 'collection':'系列',
    'countPerPack':'每包数量', 'fabricContent':'面料成分', 'fillMaterial':'填充材料',
    'fabricCareInstructions':'面料洗护说明', 'threadCount':'面料线数', 'isSet':'是否套装',
    'bedPillowSize':'床枕尺寸', 'bedStyle':'床款式', 'mattressFirmness':'床垫软硬度',
    'materialName':'面料名称', 'materialPercentage':'面料占比（%）',
    'homeDecorStyle':'家居装饰风格', 'inflexKitComponent':'套件组件',
    'items_included':'包含物品', 'law_label_disclosure':'法律标签说明',
    'leg_color':'椅腿颜色', 'leg_material':'椅腿材质', 'manufacturer':'制造商名称',
    'manufacturerPartNumber':'制造商零件编号', 'maximumLoadWeight':'最大承重',
    'modelNumber':'型号', 'multipackQuantity':'多件装数量',
    'netContentStatement':'净含量说明', 'pieceCount':'件数', 'occasion':'适用场合',
    'pattern':'图案', 'productLine':'产品线', 'seatBackHeight':'靠背高度',
    'seat_back_thickness':'靠背厚度', 'seat_color':'座面颜色', 'seatHeight':'座高',
    'seat_material':'座面材质', 'seat_width':'座宽', 'seatingCapacity':'座位数',
    'shape':'形状', 'sizeDescriptor':'尺寸描述', 'sofa_bed_size':'沙发床尺寸',
    'sportsLeague':'体育联盟', 'sportsTeam':'运动队',
    'suggested_number_of_people_for_assembly':'建议组装人数', 'theme':'主题',
    'thirdPartyAccreditationSymbolOnProductPackageCode':'产品包装第三方认证标志代码',
    'count':'总数', 'warrantyText':'保修文本', 'warrantyURL':'保修网址',
    'finish':'饰面', 'gender':'适用性别', 'recommendedRooms':'适用房间',
    'shelf_width':'隔板宽度', 'wood_tone':'木材色调', 'wood_type':'木材类型',
    'snareDrumSize':'军鼓尺寸', 'drumShellColor':'鼓腔颜色', 'frameColor':'框架颜色',
    'variantGroupId':'变体组 ID', 'variantAttributeNames':'变体属性名称',
    'isPrimaryVariant':'是否为主变体', 'swatchImages':'色样图片',
    'externalProductIdType':'外部产品标识类型', 'externalProductId':'外部产品标识',
    'MustShipAlone':'是否必须单独运输', 'automate_pricing':'自动定价',
    'minimumSellerAllowedPrice':'最低允许售价', 'maximumSellerAllowedPrice':'最高允许售价',
    'repricerStrategy':'自动调价策略', 'product_package_dimensions_depth':'包装深度',
    'product_package_dimensions_height':'包装高度', 'product_package_dimensions_width':'包装宽度',
    'product_package_weight':'包装重量', 'isPreorder':'是否预购',
    'shipsInOriginalPackaging':'是否原包装发货', 'stateRestrictions':'销售地区限制',
    'productContainsChemical':'是否含化学品', 'isElectronicComponent':'是否含电子元件',
    'batteryType':'电池类型', 'releaseDate':'发布日期',
    'electronicsIndicator':'是否含电子元件', 'chemicalAerosolPesticide':'是否含化学品、气雾剂或农药',
    'batteryTechnologyType':'电池类型', 'IsPreorder':'是否预购',
    'startDate':'开始销售日期', 'endDate':'结束销售日期',
    'externalProductIdentifier':'外部产品标识',
    'product_package_dimensions_and_weight':'产品包装尺寸和重量',
    'frameMaterial':'框架材质', 'tableHeight':'桌面高度',
    'state':'州', 'stateRestrictionsText':'地区限制说明',
    'swatchImageUrl':'色样图片地址', 'swatchVariantAttribute':'色样变体属性',
}


def plain(value):
    return html.unescape(re.sub('<[^>]*>', '', str(value or ''))).replace('\xa0', ' ').strip()


def taxonomy_options(raw):
    result = {}
    entries = raw.get('itemTaxonomy', [])
    if isinstance(entries, dict):
        entries = [entries]
    for category in entries:
        if not isinstance(category, dict):
            continue
        for group in category.get('productTypeGroup', []):
            for pt in group.get('productType', []):
                name = pt.get('productTypeName')
                if isinstance(name, str) and name.strip():
                    result[name] = dict(name=name, category=category.get('category', ''),
                                        group=group.get('productTypeGroupName', ''), description=pt.get('description', ''))
    if not result:
        raise WalmartError('沃尔玛未返回可用的 5.0 商品类型，请稍后重新获取')
    return sorted(result.values(), key=lambda x: (x['category'], x['group'], x['name']))


def normalize_spec(raw, product_type, version):
    schema = raw.get('schema', raw)
    try:
        assert schema.get('$schema', '').endswith(('draft-07/schema#', 'draft-07/schema'))
        props = schema['properties']
        item = props['MPItem']['items']['properties']
        assert product_type in item['Visible']['properties']
        assert version in props['MPItemFeedHeader']['properties']['version']['enum']
        assert 'sku' in item['Orderable']['properties']
        assert 'productIdentifiers' in item['Orderable']['properties']
    except (KeyError, TypeError, AttributeError, AssertionError):
        raise WalmartError('沃尔玛规格格式、类目或版本不匹配，已阻止使用；请重新获取官方规格') from None
    # No remote refs are followed by our validator (prevents arbitrary outbound requests).
    return schema


def sections(schema, product_type):
    item = schema['properties']['MPItem']['items']['properties']
    return dict(visible=item['Visible']['properties'][product_type], orderable=item['Orderable'],
                **{k: v for k, v in item.items() if k not in ('Visible', 'Orderable')})


def _empty_value(value):
    """Treat only genuinely blank values as absent; zero and False remain valid."""
    if value is None:
        return True
    if isinstance(value, str):
        return not plain(value)
    if isinstance(value, (list, tuple)):
        return not value or all(_empty_value(item) for item in value)
    if isinstance(value, dict):
        return not value or all(_empty_value(item) for item in value.values())
    return False


def _active_required(definition, value):
    """Resolve the required keys that are active for this value, including conditionals."""
    required = set(definition.get('required', [])) if isinstance(definition, dict) else set()
    if not isinstance(definition, dict) or not isinstance(value, dict):
        return required
    for branch in definition.get('allOf', []):
        required.update(_active_required(branch, value))
    if 'if' in definition:
        try:
            valid = Draft7Validator(definition['if']).is_valid(value)
        except Exception:
            valid = False
        required.update(_active_required(definition.get('then' if valid else 'else', {}), value))
    for keyword in ('oneOf', 'anyOf'):
        valid = []
        for branch in definition.get(keyword, []):
            try:
                if Draft7Validator(branch).is_valid(value):
                    valid.append(branch)
            except Exception:
                continue
        if len(valid) == 1:
            required.update(_active_required(valid[0], value))
    for key, dependency in definition.get('dependencies', {}).items():
        if key in value:
            required.update(dependency if isinstance(dependency, list) else _active_required(dependency, value))
    for key, dependency in definition.get('dependentRequired', {}).items():
        if key in value and isinstance(dependency, list):
            required.update(dependency)
    for key, dependency in definition.get('dependentSchemas', {}).items():
        if key in value:
            required.update(_active_required(dependency, value))
    return required


def _drop_optional_empty(value, definition):
    """Omit blank optional properties before official validation.

    An empty optional cell is different from a missing required cell. Removing it
    here prevents an empty UI placeholder from tripping minLength, enum, minItems,
    or nested object constraints while preserving every active required property.
    """
    if isinstance(value, dict) and isinstance(definition, dict):
        properties = definition.get('properties', {})
        required = _active_required(definition, value)
        result = {}
        for key, item in value.items():
            child = properties.get(key, {})
            if key not in required and _empty_value(item):
                continue
            result[key] = _drop_optional_empty(item, child)
        return result
    if isinstance(value, list) and isinstance(definition, dict):
        child = definition.get('items', {})
        return [_drop_optional_empty(item, child) for item in value]
    return value


def image_signature(digest):
    return hmac.new(read_key(), ('walmart-listing-image:v1:' + digest).encode(), hashlib.sha256).hexdigest()


def listing_media_origin():
    return os.environ.get('CATALOG_LISTING_MEDIA_ORIGIN') or os.environ.get('CATALOG_PUBLIC_ORIGIN', '')


IMAGE_SUFFIXES = {'image/jpeg': '.jpg', 'image/png': '.png'}


def public_image(value, origin, db=None):
    if not isinstance(value, str):
        raise ValueError('图片地址格式不正确')
    local = re.fullmatch(r'/api/products/images/assets/([a-f0-9]{64})', value)
    if local:
        ensure_public_url(origin)
        digest = local[1]
        parsed = urlparse(origin)
        if parsed.path not in ('', '/') or parsed.query or parsed.fragment or parsed.port not in (None, 443):
            raise ValueError('刊登图片公网地址须为 HTTPS 域名或 IP，不能包含路径或参数')
        suffix = ''
        if db is not None:
            from .database import is_postgres
            asset = db.execute('SELECT mime FROM image_objects WHERE digest=?', (digest,)).fetchone()
            if not asset and not is_postgres(db):
                asset = db.execute('SELECT mime FROM image_assets WHERE digest=?', (digest,)).fetchone()
            if not asset or asset[0] not in IMAGE_SUFFIXES:
                raise ValueError('本地刊登图片缺失或类型无效，请重新上传图片')
            suffix = IMAGE_SUFFIXES[asset[0]]
        return origin.rstrip('/') + '/api/listing-media/' + digest + '/' + image_signature(digest) + suffix
    ensure_public_url(value)
    return value


def ensure_public_url(value):
    parsed = urlparse(value)
    if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError('图片必须使用公网 HTTPS 地址；本地图片需配置服务器公网 HTTPS 地址')
    hostname = parsed.hostname.lower()
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        address = None
    if (address is not None and not address.is_global) or hostname == 'localhost' or hostname.endswith(('.localhost','.local','.internal')):
        raise ValueError('图片不能使用本机或内网地址')
    if parsed.query and ('signature=' in parsed.query.lower() or 'x-oss-expires=' in parsed.query.lower()):
        raise ValueError('图片地址带有短期访问签名，请改用稳定的公网图片地址')


def identifier_errors(identity):
    if identity['mode'] == 'exemption':
        return [] if identity['submission_id'].strip() else ['请填写沃尔玛已批准的 GTIN 豁免申请编号']
    value, kind = identity['value'], identity['type']
    length = {'UPC': (12,), 'GTIN': (14,), 'EAN': (13,), 'ISBN': (10, 13)}[kind]
    if len(value) not in length or not value.isascii() or not (value.isdigit() or kind == 'ISBN' and len(value) == 10 and value[:-1].isdigit() and value[-1] == 'X'):
        return [f'{kind} 编码长度或格式错误，请填写真实编码并保留前导零']
    if len(value) == 10:
        valid = sum((10-i)*(10 if c == 'X' else int(c)) for i,c in enumerate(value)) % 11 == 0
    else:
        digits = list(map(int, value))
        valid = (sum(n * (3 if i % 2 == 0 else 1) for i,n in enumerate(reversed(digits[:-1]))) + digits[-1]) % 10 == 0
    return [] if valid else [f'{kind} 校验位不正确，请核对商品真实编码']


def feed_item(row, schema, version, origin, *, exemption=False, stock=None, db=None):
    visible = copy.deepcopy(row['visible'])
    axes = row['visible'].get('variantAttributeNames') or []
    variant_values = row.get('variant_values') or {}
    if 'color' in axes and 'color' in variant_values:
        visible['color'] = copy.deepcopy(variant_values['color'])
    if 'mainImageUrl' in visible:
        if visible['mainImageUrl'] in (None, ''):
            raise ValueError('尚未选择主图，请从商品库同步图片或上传当前 SKU 的主图')
        visible['mainImageUrl'] = public_image(visible['mainImageUrl'], origin, db)
    if 'productSecondaryImageURL' in visible:
        visible['productSecondaryImageURL'] = [public_image(v, origin, db) for v in visible['productSecondaryImageURL']]
    if isinstance(visible.get('swatchImages'), list):
        for swatch in visible['swatchImages']:
            if isinstance(swatch, dict) and 'swatchImageUrl' in swatch:
                swatch['swatchImageUrl'] = public_image(swatch['swatchImageUrl'], origin, db)
    orderable = copy.deepcopy(row['orderable'])
    orderable['sku'] = row['platform_sku']
    identity = row['identification']
    if identity['mode'] == 'exemption':
        # The approved exemption permits omitting identifiers. Never invent a GTIN.
        orderable.pop('productIdentifiers', None)
    else:
        orderable['productIdentifiers'] = {'productIdType': identity['type'], 'productId': identity['value']}
    shapes = sections(schema, row['product_type'])
    supported = shapes['orderable']['properties']
    normalize_numbers(orderable, supported)
    normalize_numbers(visible, shapes['visible'].get('properties', {}))
    if 'inventory' in supported and stock is not None:
        orderable['inventory'] = [{'quantity':stock,'fulfillmentCenterID':row['fulfillment_center_id']}]
    if 'specProductType' in supported:
        orderable['specProductType'] = row['product_type']
    extra = copy.deepcopy(row['extra'])
    normalize_numbers(extra, shapes)
    result = dict(Orderable=orderable, Visible={row['product_type']: visible}, **extra)
    if exemption:
        # Only this one requirement is relaxed AFTER the exact store/PT/brand approval was checked.
        schema = copy.deepcopy(schema)
        requirements = schema['properties']['MPItem']['items']['properties']['Orderable'].get('required', [])
        if 'productIdentifiers' in requirements:
            requirements.remove('productIdentifiers')
    if '_ca' in schema:
        from .walmart_canada import convert_item
        return convert_item(result, schema)
    return result, schema


def chinese_schema_error(error):
    path = '.'.join(map(str, error.absolute_path))
    name = LABELS.get(str(error.path[-1]), str(error.path[-1])) if error.path else '商品资料'
    if error.validator == 'required':
        missing = [v for v in error.validator_value if isinstance(error.instance, dict) and v not in error.instance]
        # jsonschema emits one error per missing property, even though validator_value
        # contains the complete required list. Preserve the exact field for navigation.
        field = next((v for v in missing if error.message == f'{v!r} is a required property'), missing[0] if missing else '')
        message = '缺少必填项：' + LABELS.get(field, field)
        if field:
            path += '.' + field
    elif error.validator == 'enum':
        message = name + '请选择沃尔玛允许的选项'
    elif error.validator in ('oneOf', 'anyOf', 'if', 'not', 'dependencies'):
        message = name + '不符合该类目的条件要求，请检查相关属性'
    elif error.validator in ('minLength', 'minItems'):
        message = f'{name}内容不足，至少需要 {error.validator_value} ' + ('条' if error.validator == 'minItems' else '个字符')
    elif error.validator in ('maxLength', 'maxItems'):
        message = f'{name}超出上限 {error.validator_value}'
    elif error.validator == 'additionalProperties':
        from .listing_schema_cleanup import additional_fields
        fields = additional_fields(error.instance, error.schema)
        labels = [LABELS.get(key, key) + (f'（{key}）' if key in LABELS else '') for key in fields]
        message = name + '不支持以下属性：' + '、'.join(labels) if fields else name + '包含当前类目不支持的属性'
        message += '；请重新获取字段并清理旧属性'
        if fields:
            path += '.' + fields[0]
    elif error.validator == 'type':
        message = name + '格式不正确，应为 ' + str(error.validator_value)
    else:
        message = name + '不符合沃尔玛规则（' + error.validator + '）'
    return dict(path=path, message=message)


def precise_validator(schema, *, base=Draft7Validator, **kwargs):
    """Keep decimal multipleOf checks when nested official schemas repeat $schema.

    jsonschema.evolve otherwise switches our extended validator back to Draft7.
    Removing redundant declarations of the same dialect preserves its semantics.
    """
    dialect = 'draft-07' if base is Draft7Validator else 'draft-04'
    def prepare(value):
        if isinstance(value, dict):
            return {k: v if k in ('enum','const','default','examples') else prepare(v) for k, v in value.items()
                    if not (k == '$schema' and isinstance(v, str) and
                            v.endswith((dialect + '/schema#', dialect + '/schema')))}
        if isinstance(value, list):
            return [prepare(v) for v in value]
        return value

    def exact_multiple(validator, step, instance, definition):
        if isinstance(instance, (int, float, Decimal)) and not isinstance(instance, bool):
            if Decimal(str(instance)) % Decimal(str(step)) != 0:
                yield ValidationError('金额或数值精度不符合要求')

    cls = validators.extend(base, {'multipleOf': exact_multiple})
    return cls(prepare(schema), **kwargs)


def schema_errors(schema, item, version, *, validators=None):
    def refuse(uri):
        raise NoSuchResource(ref=uri)
    from .walmart_markets import header
    from jsonschema.validators import validator_for
    # Empty optional cells are equivalent to omitted cells. Keep active required
    # fields intact so their missing-value errors remain visible to operators.
    checked_item = copy.deepcopy(item)
    try:
        product_type = next(iter(checked_item.get('Visible', {})))
        shape = sections(schema, product_type)
        checked_item['Orderable'] = _drop_optional_empty(checked_item.get('Orderable', {}), shape['orderable'])
        checked_item['Visible'][product_type] = _drop_optional_empty(
            checked_item['Visible'].get(product_type, {}), shape['visible'])
        for section_name, section_shape in shape.items():
            if section_name not in ('visible', 'orderable') and section_name in checked_item:
                checked_item[section_name] = _drop_optional_empty(checked_item[section_name], section_shape)
    except (KeyError, StopIteration, TypeError):
        checked_item = copy.deepcopy(item)
    payload = dict(MPItemFeedHeader=header(schema, version), MPItem=[checked_item])
    try:
        # Reuse only the identical immutable spec in this validation pass. A modified
        # exemption or translated Canadian schema must never use another row's rules.
        cached = validators.get(id(schema)) if validators is not None else None
        if cached and cached[0] is schema:
            validator = cached[1]
        else:
            validator = precise_validator(schema, base=validator_for(schema) if '_ca' in schema else Draft7Validator,
                                          registry=Registry(retrieve=refuse), format_checker=FormatChecker())
            if validators is not None:
                validators[id(schema)] = (schema, validator)
        errors = [chinese_schema_error(e) for e in validator.iter_errors(payload)]
    except Exception:
        return [dict(path='', message='官方规格含无法解析的约束，不能确认资料完整；请重新获取规格并联系维护人员')]
    visible = next(iter(checked_item['Visible'].values()))
    for label, fields in (('Orderable', checked_item['Orderable']), ('Visible.' + next(iter(item['Visible'])), visible)):
        for key in normalize_numbers(dict(fields), {}):
            errors.append(dict(path=f'MPItem.0.{label}.{key}', message=LABELS.get(key, key) + '必须为整数'))
    content = {**checked_item['Orderable'], **visible} if '_ca' in schema else visible
    for key in ('productName', 'shortDescription'):
        value = content.get(key)
        if isinstance(value, dict) and '_ca' in schema:
            value = value.get('en')
        if not plain(value):
            errors.append(dict(path='MPItem.0.Visible.' + next(iter(item['Visible'])) + '.' + key, message=LABELS[key] + '不能为空'))
    for index, feature in enumerate(content.get('keyFeatures', [])):
        if isinstance(feature, dict) and '_ca' in schema:
            feature = feature.get('en')
        if not plain(feature):
            errors.append(dict(path=f'MPItem.0.Visible.{next(iter(item["Visible"]))}.keyFeatures.{index}',message=f'第 {index+1} 条卖点不能为空或仅包含空白 HTML'))
    if '_ca' in schema:
        pt=schema['_ca']['product_type']
        for error in errors:
            for key in schema['_ca']['moved']:
                error['path']=re.sub(r'^MPItem\.0\.Orderable\.'+re.escape(key)+r'(?=\.|$)',
                    'MPItem.0.Visible.'+pt+'.'+key,error['path'])
            error['path']=re.sub(r'\.en(?=\.|$)', '', error['path'])
    return errors[:200]


def primary_image_error(text):
    return bool(re.search(r'\b(?:main\s*image(?:\s*url)?|primary\s+image)\b', text, re.I))


def upstream_reason(errors):
    """Provide concise Chinese categories while retaining the original codes/text."""
    result = []
    for error in errors if isinstance(errors, list) else []:
        if not isinstance(error, dict):
            continue
        code, original = str(error.get('code', '')).strip()[:150], str(error.get('description', ''))[:1500]
        text = (code + ' ' + original).lower()
        if any(s in text for s in ('gtin', 'upc', 'product id', 'productidentifier')):
            message = '商品编码或豁免未通过，请核对 GTIN／UPC 及品牌、类目'
        elif primary_image_error(text):
            message = '沃尔玛未取得可用主图，请检查主图链接的公网访问及图片要求后重新提交'
        elif any(s in text for s in ('image', 'picture')):
            message = '商品图片未通过，请检查公网访问、格式及图片要求'
        elif 'content quality' in text or 'content_quality' in text:
            message = '商品因内容质量问题未发布，请核对商品类型与实物是否匹配，并检查标题、品牌、描述及属性的一致性'
        elif any(s in text for s in ('required', 'missing', 'mandatory')):
            fields = [label for key,label in LABELS.items() if re.search(r'(?<![a-z0-9_])'+re.escape(key.lower())+r'(?![a-z0-9_])', original.lower())]
            message = '缺少必填资料：'+'、'.join(dict.fromkeys(fields)) if fields else '缺少沃尔玛必填资料，请按原始提示补齐属性'
        elif 'price' in text:
            message = '价格未通过，请核对售价和平台价格政策'
        elif any(s in text for s in ('category', 'product type', 'producttype')):
            message = '商品类目或属性不匹配，请检查所选类目'
        elif any(s in text for s in ('duplicate', 'already exist', 'sku')):
            message = '商品或 SKU 存在冲突，请核对该店铺已有商品'
        elif any(s in text for s in ('compliance', 'prohibited', 'restricted', 'policy')):
            message = '商品正在审核或受到平台限制，请检查合规要求'
        elif any(s in text for s in ('system', 'timeout', 'internal')):
            message = '沃尔玛系统处理异常，确认失败后可重试'
        else:
            message = '沃尔玛未通过此商品，请展开原始原因并修正'
        result.append(dict(code=code, message=message, original=original))
    return result
