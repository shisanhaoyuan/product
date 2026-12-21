# 按同一 SKU 补充描述性资料。
# 价格、库存等时效性数据继续使用本轮已固定的来源值。
"""Read-only, same-SKU supplements; prices/inventory and catalog edits stay frozen."""
import copy
import json
import re

from .listing_generation import empty, source_facts
from .listing_ai_client import ListingAIError
from .prelisting import fingerprint


def live_attributes(saved, observed):
    """同 ASIN 实测的属性优先；Colour、color_name 等同义键仅保留本页最终选中值。"""
    from .listing_variant_rules import name
    latest = {name(k): (k, v) for k, v in observed.items() if not empty(v)}
    return {k: v for k, v in saved.items() if name(k) not in latest} | dict(latest.values())


# 从亚马逊来源页面结果提取当前商品的描述性事实。
def amazon_details(html,asin):
    from .images import needs_verification, HumanVerificationRequired, ProductHTML
    from .source_capture import Document
    if needs_verification(html):
        raise HumanVerificationRequired('来源需要人工验证')
    identity=ProductHTML();identity.feed(html)
    if identity.asins!={asin}:
        raise ListingAIError('补采页面 ASIN 与当前子商品不一致')
    root=Document(html).root
    # 新版详情表已在 DOM 中，折叠不代表无资料。只解除明确规格区域的隐藏标记，报价仍使用原始可见性规则。
    def expose_details(node, inside=False):
        inside = inside or node.attrs.get('id') in {'productDetails_expanderSectionTables', 'productFactsDesktopExpander'}
        if inside:
            for key in ('hidden', 'style', 'aria-hidden'):
                node.attrs.pop(key, None)
            node.attrs['class'] = ' '.join(c for c in node.attrs.get('class', '').split() if c != 'aok-hidden')
        for part in node.parts:
            if hasattr(part, 'attrs'):
                expose_details(part, inside)
    expose_details(root)
    # Exclude Amazon's hidden input, which reuses the productTitle ID.
    title=[node for node in root.ids('productTitle') if node.tag!='input' and node.text()]
    subtitles=root.ids('jiwu-subtitle','productSubtitle','subtitle_feature_div')
    # The live Amazon layout uses this class inside the title section.
    subtitles.extend(node for section in root.ids('titleSection') for node in section.nodes()
                     if 'dp-title-differentiators' in node.attrs.get('class','').split())
    features=[n.text() for section in root.ids('feature-bullets','featurebullets_feature_div') for n in section.nodes()
              if n.tag=='li' and n.text()]
    description=root.ids('productDescription')
    attrs={}
    for section in root.ids('productOverview_feature_div','productDetails_techSpec_section_1','productDetails_detailBullets_sections1',
                            'productDetails_techSpec_section_2','productDetails_db_sections',
                            'technicalSpecifications_section_1','technicalSpecifications_section_2',
                            'productDetails_expanderSectionTables','productFactsDesktopExpander'):
        for tr in (n for n in section.nodes() if n.tag=='tr'):
            labels=[n.text() for n in tr.nodes() if n.tag=='th']
            values=[n.text() for n in tr.nodes() if n.tag=='td']
            if len(labels)==len(values)==1 and labels[0] and values[0]:
                attrs[labels[0]]=values[0]
            elif not labels and len(values)==2 and all(values):
                attrs[values[0]]=values[1]
    for section in root.ids('detailBullets_feature_div','productFactsDesktopExpander'):
        for node in section.nodes():
            if node.tag=='li':
                match=re.match(r'^([^:：]{1,120})[:：]\s*(.+)$',node.text().replace('\u200e','').replace('\u200f',''))
                if match:attrs.setdefault(match[1].strip(),match[2].strip())
    for node in root.ids('jiwu-attributes'):
        try:
            selected=json.loads(node.text())
            if isinstance(selected,dict):
                for key,value in selected.items():
                    if isinstance(value, list):
                        from .listing_variant_rules import color_text, name
                        if name(key) == 'color':
                            value = color_text(value)
                    if isinstance(value,str) and len(key)<=160 and len(value)<=500:
                        # 选中的变体属性高于详情表的默认值，统一别名后避免 Color 与 color_name 冲突。
                        attrs=live_attributes(attrs, {key:value})
        except ValueError:pass
    subtitle_text = ''
    for subtitle in subtitles:
        try:
            value=json.loads(subtitle.text()) if subtitle.attrs.get('id')=='jiwu-subtitle' else subtitle.text()
        except ValueError:
            value=subtitle.text()
        if isinstance(value,str) and value.strip():
            subtitle_text=value.strip()
            break
    return {'content.copy':dict(title=title[0].text() if len(title)==1 else '',
            subtitle=subtitle_text,
            features=list(dict.fromkeys(features)),description=description[0].text() if len(description)==1 else ''),
            'content.attributes':attrs}


# 按同一 SKU 汇总可核对的补充事实及冲突，保留已有交易字段。
def supplement_facts(catalog,source,item,variant,ai,amazon_details_data=None, *, live=True):
    facts=source_facts(source,item,variant)
    if not getattr(ai.settings,'supplement',False) and amazon_details_data is None:
        return facts,dict(state='disabled')
    if source.get('source') in ('GigaB2B', 'GigaB2B_CA', 'Saleyee'):
        from .listing_shared_collection import has_listing_content
        if has_listing_content(variant.get('content') or {}):
            return facts, dict(state='catalog', message='使用商品库已保存的供应商详情')
    from .images import HumanVerificationRequired,fetch_amazon_page_with_verification
    try:
        if source['source'] in ('GigaB2B', 'GigaB2B_CA'):
            from .giga import GigaSettings,GigaCanadaSettings,GigaClient,indexed
            settings=GigaCanadaSettings() if source['source']=='GigaB2B_CA' else GigaSettings()
            with catalog.connect() as db:
                stored=db.execute('SELECT namespace FROM listings WHERE id=?',(item['listing_id'],)).fetchone()
            if not settings.configured or not stored or stored['namespace']!=settings.namespace:
                return facts,dict(state='unavailable',message='当前云仓 API 账号与该来源不一致或未配置，使用已核验快照')
            detail=indexed(GigaClient(settings).query('detail',{'skus':[variant['sku']]}),[variant['sku']],'补采详情')[variant['sku']]
            supplemented=copy.deepcopy(source)
            supplemented.setdefault('source_facts',{}).setdefault('giga',{})['detail']=detail
            collected=source_facts(supplemented,item,variant)
        elif source['source']=='Saleyee':
            from .saleyee import SaleyeeSettings,SaleyeeClient,index_rows
            settings=SaleyeeSettings()
            with catalog.connect() as db:
                stored=db.execute('SELECT namespace FROM listings WHERE id=?',(item['listing_id'],)).fetchone()
            if not settings.configured or not stored or stored['namespace']!=settings.namespace:
                return facts,dict(state='unavailable',message='当前赛盈 API 账号与该来源不一致或未配置，使用已有快照')
            result=SaleyeeClient(settings).query('detail',{'Skus':[variant['sku']],'PageIndex':1,'PageSize':30})
            detail=index_rows(result['ProductInfoList'],[variant['sku']])[variant['sku']]
            supplemented=copy.deepcopy(source)
            supplemented.setdefault('source_facts',{}).setdefault('saleyee',{})['detail']=detail
            collected=source_facts(supplemented,item,variant)
        elif source['source'].casefold() in ('amazon','amazon_ca'):
            asin=variant.get('asin','')
            if not re.fullmatch('[A-Z0-9]{10}',asin):
                return facts,dict(state='unavailable',message='当前 SKU 缺少明确 ASIN，未猜测来源链接')
            from .amazon_markets import source_market
            market=source_market(source['source'])
            collected=amazon_details_data if amazon_details_data is not None else amazon_details(
                fetch_amazon_page_with_verification(asin,market),asin)
            collected = {key: value for key, value in collected.items() if key != 'capture_checks'}
        else:
            return facts,dict(state='unavailable',message='该来源暂未配置定向补采适配器')
        conflicts=[]
        copy_differences=[]
        dynamic_changes=[]
        # 将一组新事实按来源与已有值比较，记录可补入的键或冲突。
        def merge(old,new,path):
            if isinstance(old,dict) and isinstance(new,dict):
                result=copy.deepcopy(old)
                for key,value in new.items():
                    result[key]=merge(old.get(key),value,path+'.'+key)
                return result
            if empty(old):
                return new
            if not empty(new) and old!=new:
                if source['source'].casefold() in ('amazon','amazon_ca') and path.startswith('.content.attributes.') and (
                    live or re.sub(r'[^a-z0-9]', '', path.split('.')[-1].casefold()) in {
                        'bestsellersrank','bestsellerrank','amazonsbestsellersrank','customerreviews','customerrating',
                        'customerratings','ratings','numberofratings','numberofreviews','reviewcount','ratingcount'}):
                    dynamic_changes.append(dict(path=path, before=old, after=new))
                    return copy.deepcopy(new)
                elif source['source'].casefold() in ('amazon','amazon_ca') and path.startswith('.content.copy.'):
                    # ERP copy is deliberately rewritten for the target brand/store.
                    # Keep it and expose live copy separately; it is not an identity conflict.
                    copy_differences.append(path)
                    if live:
                        return copy.deepcopy(new)
                else:
                    conflicts.append(path)
            return old
        result=merge(facts,collected,'')
        if live and source['source'].casefold() in ('amazon','amazon_ca'):
            result['content.attributes'] = live_attributes(facts.get('content.attributes') or {}, collected.get('content.attributes') or {})
        if copy_differences:
            result['amazon_live_copy'] = copy.deepcopy(collected.get('content.copy', {}))
        # Record supplemental facts independently; do not silently rebase prices,
        # source timestamps or the existing prelisting business snapshot.
        return result,dict(state='conflict' if conflicts else 'complete',conflicts=conflicts[:40],
            copy_differences=copy_differences[:40],
            dynamic_changes=dynamic_changes[:40],
            digest=fingerprint(collected),facts=collected,
            message=('补采规格与已有来源不同：' + '、'.join(p.removeprefix('.content.attributes.') for p in conflicts[:10]) + '；请核对这些字段后刷新来源'
                     if conflicts else '同 ASIN 文案已核对，来源与目标店铺文案分别保存'
                     if copy_differences else '同 SKU 补采完成；价格库存仍按冻结快照校验'))
    except HumanVerificationRequired:
        return facts,dict(state='verification_required',message='来源需要人工验证，请在商品档案完成来源采集后重新生成',
            listing_id=item['listing_id'],source_sku=variant['sku'],asin=variant.get('asin',''))
    except Exception:
        return facts,dict(state='failed',message='该 SKU 来源补采失败，保留已核验来源及现有售价库存')


def blocking_source_conflict(source, collection):
    """Classify source differences that must stop generation rather than only be reported."""
    if collection.get('state') != 'conflict':
        return False
    if str(source.get('source', '')).casefold() not in ('amazon', 'amazon_ca'):
        return True
    conflicts = collection.get('conflicts') or []
    # Catalog facts remain the generation input here. A prior capture's changed
    # product attributes are shown as a warning; they cannot deadlock filling.
    return not conflicts or any(
        not isinstance(path, str) or not path.startswith('.content.attributes.')
        for path in conflicts
    )
