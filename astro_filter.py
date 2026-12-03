import re

AD_NOISE_RE = re.compile(r"(招生|报名|开班|学费|课程表|通知|公告|购书|书目|目录|转载|版权声明|微信号|公众号|咨询预约|客服)")
PLANETS_RE = re.compile(r"(太阳|太阴|火星|水星|木星|金星|土星|罗睺|计都|紫气|月孛)")
HOUSES_RE = re.compile(r"(命宫|财帛|兄弟|田宅|男女|奴仆|夫妻|疾厄|迁移|官禄|福德|相貌|命度|身度|安命|立命)")
MECHANICS_RE = re.compile(r"(二十八宿|宿度|躔|守|照|拱|冲|夹|犯|化禄|化权|化科|化忌|天官|天印|天福|天耗|天荫|天刑|天囚|天暗|升殿|入庙|失陷|三方四正|限度|行限|流年|大限|星盘|七政|四余)")
LOGIC_RE = re.compile(r"(若|凡|主|则|遇|逢|见|喜|忌|吉|凶|格局|断曰|云|大盘|行情|周期)")

def is_high_value_astro(title: str, content: str) -> tuple[bool, str]:
    t, c = (title or "").strip(), (content or "").strip()
    if len(c) < 350:
        return False, "too_short"
    if AD_NOISE_RE.search(t) and len(c) < 1200:
        return False, "ad_or_notice"
    hits = len(set(PLANETS_RE.findall(c))) + len(set(HOUSES_RE.findall(c))) + len(set(MECHANICS_RE.findall(c)))
    if hits < 3 or not MECHANICS_RE.search(c):
        return False, "low_astro_density"
    if not LOGIC_RE.search(c):
        return False, "no_rule_logic"
    return True, "ok"
