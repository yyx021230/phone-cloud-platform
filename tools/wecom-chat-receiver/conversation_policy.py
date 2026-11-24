"""Local chat scope: human conversations, excluding confirmed application entries."""

# The first four are user-specified system entries; 一周小结 was observed in
# WeCom's 应用提醒 search section on 201. Do not match substrings or customer names.
APPLICATION_NAMES = frozenset({'客户朋友圈', '打卡', '行业资讯', '客户联系', '一周小结'})
SEND_ACTIVITIES = frozenset({
    '.msg.controller.ExternalWechatUserMessageListActivity',
    '.msg.controller.ExternalGroupMessageListActivity',
    '.msg.controller.MessageListActivity',
})


def application_entry(name, kind):
    return kind == 'non_customer' and name.strip() in APPLICATION_NAMES


def verified_application_evidence(name, evidence):
    if not isinstance(evidence,dict) or evidence.get('name')!=name.strip():return False
    if evidence.get('source')=='search_application':return evidence.get('section')=='应用提醒'
    return (evidence.get('source')=='stable_non_chat' and evidence.get('samples',0)>=3
            and evidence.get('loaded') is True and evidence.get('composer') is False
            and evidence.get('other_editor') is False and evidence.get('stable_seconds',0)>=2)
