"""旧 ERP 状态不代表当前沃尔玛草稿缺项；兼容已持久化的校验报告。"""
import copy

LOCAL_EDIT_FLAG = '存在本地手工修改，尚未同步 ERP 或重新核验'
LEGACY_SOURCE_FLAGS = frozenset({
    '商品填写尚未核验完整', LOCAL_EDIT_FLAG, '来源核验时间格式无效，请核对来源记录',
    '商品库来源价格、库存或内容已变化，请刷新来源并重新校验',
    '来源商品资料已更新，请重新校验', '本地编辑与最新来源存在冲突，请先处理', '本地编辑与最新来源有冲突，请先处理',
})
LOCAL_EDIT_NOTE = '商品库资料已有本地更新，刊登按当前草稿内容校验，无需同步 ERP'


def is_legacy_issue(issue):
    """仅识别无字段路径的旧状态，保留实际字段错误和平台退回原因。"""
    return not issue.get('path') and issue.get('message') in LEGACY_SOURCE_FLAGS


def has_legacy_issues(report):
    """识别需要按行清理的历史提示。"""
    return any(is_legacy_issue(issue) for row in report.get('rows', {}).values()
               for issue in row.get('errors', []))


def current_report_hints(report):
    """清理旧提示但不授予提交资格；受影响行仍需按实际草稿完成最终校验。"""
    if report.get('refresh_error') in LEGACY_SOURCE_FLAGS:
        report = {k:v for k,v in report.items() if k != 'refresh_error'}
    if not has_legacy_issues(report):
        return report
    result = copy.deepcopy(report)
    for row in result.get('rows', {}).values():
        errors = row.get('errors', [])
        cleaned = [issue for issue in errors if not is_legacy_issue(issue)]
        if len(cleaned) != len(errors):
            row.update(errors=cleaned, valid=False, diagnostic_only=True)
    result['valid_count'] = sum(bool(row.get('valid')) and not row.get('diagnostic_only')
                                for row in result.get('rows', {}).values())
    if not result['valid_count']:
        result.update(current=False, advisory=True)
    return result
