"""Observed resource identities, keyed by WeCom build (not display version)."""
import re

from receiver import ReceiveError

PACKAGE = 'com.tencent.wework'
BASE_BUILD = '84802'
NEW_BUILD = '86360'
RECEIVE_BUILD = '86656'
# Paired native snapshots of the same list, search and group on 203/204.
# Unknown resources in a newer build must never collide with an old selector.
NEW_TO_BASE = {
    'o6v': 'o6j', 'o7m': 'o7a', 'ibs': 'ibi', 'dbe': 'db5',
    'lbh': 'lb8', 'pzp': 'pzd', 'm0r': 'm0f',
    'l_h': 'l_8', 'mid1Txt': 'mid1Txt', 'right1Txt': 'right1Txt',
    'iue': 'iu5', 'j6b': 'j62', 'cyp': 'cyi', 'iy0': 'ixq',
    'iua': 'iu1',
    'j3l': 'j3b', 'j3y': 'j3o', 'j7g': 'j77', 'ixl': 'ixb',
    'ixk': 'ixa', 'j36': 'j2w', 'j3n': 'j3d', 'j3s': 'j3i',
    'j4l': 'j4b', 'j4k': 'j4a', 'j4j': 'j4_', 'izs': 'izi',
    'izu': 'izk', 'ium': 'iuc', 'itr': 'ith',
    'j1u': 'j1k', 'hpy': 'hpo', 'nwf': 'nw4', 'e31': 'e2r',
    'khw': 'khm', 'izk': 'iza', 'iyo': 'iye', 'iyp': 'iyf',
    'kjc': 'kj3',
    # Paired 203/204 quote-reply snapshots, including clipped and complete
    # bodies (2026-11-18). These are observed roles, not numeric offsets.
    'itw': 'itm', 'iuy': 'iuo', 'kzu': 'kzk', 'iuv': 'iul',
    'kzv': 'kzl', 'kzt': 'kzj',
}


# 210/212 message list and 212's verified personal WeChat chat. This
# receive profile is deliberately limited to selectors observed on screen.
WECHAT_RECEIVE_TO_BASE = {
    'o6w': 'o6j', 'o7n': 'o7a', 'dbe': 'db5', 'ibt': 'ibi',
    'lbi': 'lb8', 'pzq': 'pzd', 'j6c': 'j62', 'iuf': 'iu5',
    'cyp': 'cyi', 'its': 'ith', 'j3m': 'j3b', 'iun': 'iuc',
}
READ_PROFILES = {NEW_BUILD: NEW_TO_BASE, RECEIVE_BUILD: WECHAT_RECEIVE_TO_BASE}


def verified_build(raw):
    matches = re.findall(r'(?m)^\s*versionCode=(\d+)\b', raw)
    if len(matches) != 1 or matches[0] not in (BASE_BUILD, *READ_PROFILES):
        raise ReceiveError('chat_wecom_build_unsupported')
    return matches[0]


def resource_id(value, build):
    if build == BASE_BUILD:
        return value
    profile = READ_PROFILES.get(build)
    if profile is None:
        raise ReceiveError('chat_wecom_build_unsupported')
    if not value.startswith(PACKAGE + ':id/'):
        return value
    key = value.split('/', 1)[1]
    return (PACKAGE + ':id/' + profile[key] if key in profile
            else PACKAGE + ':unmapped-' + build + '/' + key)


def badge_dump(raw, build):
    if build == BASE_BUILD:
        return raw
    # Keep unknown identifiers distinct in the lightweight hierarchy as well.
    profile = READ_PROFILES.get(build)
    if profile is None:
        raise ReceiveError('chat_wecom_build_unsupported')
    return re.sub(r'app:id/(\w+)', lambda m: 'app:id/' +
                  profile.get(m[1], 'unmapped_' + build + '_' + m[1]), raw)
