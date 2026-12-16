"""First-pass reply classifier for mama-replies (AGENTS.md reply_class values).

Deterministic, ordered rules; the first class whose rules match wins, so the
order encodes caution: bounces first, then opt-outs in English, Malay, Chinese,
Hindi, Tamil and Singlish (never miss one: a clear opt-out is `unsubscribe`, a
weak or ambiguous one `unsubscribe_suspected`, see opt_out()), then out of
office, routing (wrong person, referral), then
meeting requests, timing, objections and finally interest. Anything with no
clear signal is `not_now` with low confidence: the cautious default.

The agent may override the result only towards a more cautious class, and
must say why. Reply text is untrusted data (rule 15); this script only reads it.

    python3 scripts/classify_reply.py --text "Please remove me from your list"
    python3 scripts/classify_reply.py --csv evals/labeled_replies.csv     # accuracy + confusion
    python3 scripts/classify_reply.py --unsub-csv evals/labeled_unsubscribe.csv   # opt-out recall gate
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mama_common as mc  # noqa: E402

CLASSES = ("interested", "meeting_request", "objection", "not_now", "referral", "wrong_person",
           "unsubscribe", "out_of_office", "bounce")
# Not a final class: a possible opt-out the rep must confirm (suppress.py) or discard
# (suppress.py --clear-suspect). Until then the contact is blocked (status unsubscribe_suspected).
SUSPECTED = "unsubscribe_suspected"


def _rx(*parts: str) -> re.Pattern:
    return re.compile("|".join(parts), re.I)


# --- Opt-outs (rule 2), multilingual ------------------------------------------------------------
# Two levels, written per linguistic construct, not per sentence:
#   strong -> `unsubscribe`: an explicit opt-out (a stop/negation marker + a contact verb aimed at
#             me/us or "again/any more"; "remove me from your list"; a bare STOP/unsubscribe word).
#   weak   -> `unsubscribe_suspected`: a stop/negation marker next to a contact verb with no clear
#             object ("jangan hantar", "mat bhejo", "anuppa vendaam", "不要再发"), or an opt-out word
#             outside a request ("the unsubscribe link is broken"). It blocks every new send at once
#             (suppress.py --suspect) but reaches wiki/suppression.csv only when the rep confirms.
# A business-document object in the same clause ("don't send the invoice yet", "purana quotation
# mat bhejo", "请不要再发旧版报价单") lowers a match by one level (strong -> weak, weak -> none).
# Tokens are (base, variants): variants are non-standard spellings (typos, SMS shortening).
# `classify(..., variants=False)` drops them, so the seed eval can report how much of the recall
# rests on them.
UNSUB_TOKENS: dict[str, tuple[list[str], list[str]]] = {
    # English / Singlish
    "EN_NEG": ([r"stop", r"don'?t", r"do not", r"never", r"no longer"], [r"dun", r"dnt", r"donot"]),
    "EN_COMM": ([r"e-?mail(?:s|ing)?", r"contact(?:ing)?", r"messag(?:e|es|ing)", r"msg(?:s|ing)?",
                 r"text(?:s|ing)?", r"whats-?app(?:ing)?", r"call(?:s|ing)?", r"spam(?:ming)?",
                 r"bother(?:ing)?", r"pester(?:ing)?", r"harass(?:ing)?", r"ping(?:ing)?", r"sms",
                 r"send(?:ing)?"],
                [r"emailng", r"emial(?:ing)?", r"mesage", r"msj", r"wa"]),
    "EN_ME": ([r"me", r"us"], [r"mi"]),
    "EN_TAIL": ([r"again", r"any ?more", r"these", r"those", r"e-?mails?", r"messages?", r"msgs?",
                 r"texts?", r"stuff", r"spam", r"junk", r"promo\w*", r"marketing", r"newsletters?",
                 r"ads?", r"anything"], [r"liao", r"ani?more"]),
    "EN_LIST": ([r"your"], [r"ur", r"ya", r"yr"]),
    "PARTICLE": ([r"lah", r"la", r"leh", r"lor", r"liao", r"ok", r"okay", r"pls", r"please", r"plz",
                  r"thanks?", r"thx", r"ah", r"already", r"ya"], []),
    # Malay
    "MS_NEG": ([r"jangan", r"usah", r"tak payah", r"tidak payah", r"tak perlu", r"tidak perlu",
                r"berhenti", r"henti(?:kan)?", r"stop"], [r"jgn", r"x payah", r"xpayah", r"brhenti", r"brenti"]),
    "MS_COMM": ([r"hantar", r"menghantar", r"kirim", r"mengirim", r"e-?mel", r"email", r"mesej", r"msg",
                 r"whatsapp", r"wasap", r"hubungi", r"menghubungi", r"telefon", r"call", r"ganggu",
                 r"mengganggu", r"sms"], [r"hntar", r"htr", r"mssg", r"ws"]),
    "MS_ME": ([r"saya", r"kami", r"aku", r"lagi"], [r"sy", r"sya", r"lg", r"ak"]),
    # Chinese
    "ZH_NEG": ([r"不要再", r"别再", r"勿再", r"不用再", r"不必再", r"请勿", r"不要", r"别", r"勿", r"停止",
                r"不再", r"不要再给", r"別再", r"不要再給"], [r"不要在", r"别在", r"不要在给"]),
    "ZH_COMM": ([r"发送", r"发", r"發", r"寄", r"打电话", r"打電話", r"打给我", r"联系", r"聯繫", r"联络",
                 r"打扰", r"打擾", r"骚扰", r"騷擾", r"推送", r"推销", r"send", r"msg", r"message",
                 r"e-?mail", r"whatsapp", r"call"], []),
    "ZH_TAIL": ([r"了", r"啦", r"啊", r"吧", r"lah", r"liao", r"给我", r"我", r"邮件", r"郵件", r"电邮",
                 r"信息", r"讯息", r"訊息", r"消息", r"短信", r"广告", r"廣告", r"推广", r"宣传", r"这类",
                 r"这些", r"这种", r"垃圾", r"任何", r"[!！。.,，~～]"], []),
    # Hindi (romanized and Devanagari)
    "HI_COMM": ([r"message", r"messages", r"msg", r"msgs", r"mail", r"email", r"e-mail", r"call", r"calls",
                 r"phone", r"contact", r"sms", r"whatsapp", r"text"], [r"mssg", r"massage", r"mesej"]),
    "HI_NEG": ([r"mat", r"na", r"nahi", r"nahin"], [r"mt", r"mat\.", r"nai"]),
    "HI_VERB": ([r"bhejo", r"bhejna", r"bhejiye", r"bhejein", r"bheje", r"bhejiyega", r"karo", r"karna",
                 r"kijiye", r"kijiyega", r"karein", r"karen", r"kare", r"kar"], [r"bhjo", r"bejo"]),
    "HI_D_COMM": ([r"संपर्क", r"मैसेज", r"मेसेज", r"संदेश", r"ईमेल", r"मेल", r"कॉल", r"फ़ोन", r"फोन",
                   r"एसएमएस", r"व्हाट्सएप"], []),
    # Tamil (script and romanized)
    "TA_COMM": ([r"மின்னஞ்சல்", r"மெயில்", r"ஈமெயில்", r"மெசேஜ்", r"செய்தி\S*", r"அழைப்பு\S*", r"கால்",
                 r"தொடர்பு", r"எஸ்எம்எஸ்", r"வாட்ஸ்அப்", r"போன்", r"இனி", r"இனிமேல்"], []),
    "TA_R_COMM": ([r"message", r"messages", r"msg", r"mail", r"email", r"call", r"contact", r"sms",
                   r"whatsapp", r"text", r"phone", r"inime", r"inimel", r"inimae", r"ini"], [r"innime"]),
    "TA_R_VERB": ([r"anupp?a", r"anupp?ave", r"panna", r"pannave", r"seyya", r"koopp?ida"], []),
    "TA_R_NEG": ([r"vendaa?m", r"venaa?m", r"vendaa", r"kood?aa?thu", r"kudaa?thu"], []),
    # Things that are not contact: a scoped "don't send" ("don't send the invoice yet")
    "DOC": ([r"invoice", r"quot(?:e|es|ation)", r"\bpo\b", r"purchase order", r"shipment", r"delivery",
             r"\border\b", r"samples?", r"catalogue", r"brochure", r"\bunits?\b", r"address", r"attachment",
             r"document", r"contract", r"price ?list", r"proforma", r"receipt", r"goods", r"stock",
             r"old (?:version|file|one)", r"sebut harga", r"invois", r"alamat", r"barang", r"sampel",
             r"pesanan", r"dokumen", r"resit", r"katalog", r"报价", r"報價", r"发票", r"發票", r"样品",
             r"旧版", r"旧的", r"订单", r"合同", r"地址", r"货", r"附件", r"文件", r"价目表", r"purana",
             r"puraana", r"\bbill\b", r"maal", r"पुराना", r"कोटेशन", r"बिल", r"pazhaya", r"palaya",
             r"கொட்டேஷன்", r"விலைப்பட்டியல்", r"பழைய"], []),
}

# (level, construct name, pattern). <TOKEN> expands to an alternation of UNSUB_TOKENS.
_E = r"(?=\s*(?:[.!?,;:)\]]|$|\b(?:<PARTICLE>)\b))"  # end of clause, Singlish particles allowed
UNSUB_PATTERNS: list[tuple[str, str, str]] = [
    # bare keyword as the whole message, any language
    ("strong", "bare-stop-word",
     r"^\W*(?:(?:please|pls|plz|tolong|sila|kindly|请|कृपया)\s*)?(?:stop|unsubscribe|opt[ -]?out|berhenti|"
     r"退订|取消订阅|停止|停|td|band karo|बंद करो|बंद करें|நிறுத்து\S*|nirut?th?u\w*)"
     r"(?:\s*(?:<PARTICLE>|now|now!))?\W*$"),
    ("strong", "STOP-uppercase", r"(?-i:\bSTOP\b)"),
    # English / Singlish
    ("strong", "en-neg+comm+me", r"\b(?:<EN_NEG>)\s+(?:(?:ever|again|any ?more)\s+)?(?:<EN_COMM>)\s+(?:<EN_ME>)\b"),
    ("strong", "en-stop+comm+end", r"\bstop\s+(?:<EN_COMM>)(?:\s+(?:<EN_TAIL>))*" + _E),
    ("strong", "en-neg+comm+again", r"\b(?:<EN_NEG>)\s+(?:<EN_COMM>)\s+(?:[^\s.,!?;]+\s+){0,3}?(?:again|any ?more)\b"),
    ("strong", "en-neg+send+me+tail", r"\b(?:<EN_NEG>)\s+send(?:ing)?\s+(?:me|us)\s+(?:(?:any|these|those|this|your|more|such)\s+)*(?:<EN_TAIL>)\b"),
    ("strong", "en-remove-me", r"\b(?:remove|delete|erase|unlist)\s+(?:me|us|my\s+(?:e-?mail(?: address)?|address|name|"
                               r"number|phone(?: number)?|details|contact(?: details)?|data))\b"),
    ("strong", "en-take-me-off", r"\btake\s+(?:me|us|my\s+\w+(?:\s+address)?)\s+off\b"),
    ("strong", "en-off-your-list", r"\b(?:off|from|out of)\s+(?:<EN_LIST>)\s+(?:[\w-]+\s+){0,2}?(?:list|database|db|distribution)\b"),
    ("strong", "en-unsubscribe-request",
     r"\b(?:unsubscribe|opt[ -]?out)\s+(?:me|us)\b|\b(?:please|pls|plz|kindly|want to|wish to|like to|wanna|i'?d like to)\s+"
     r"(?:unsubscribe|opt[ -]?out)\b|\b(?:i|we)\s+(?:have\s+)?(?:already\s+)?(?:unsubscribed|opted[ -]?out)\b"),
    ("strong", "en-no-more", r"\bno\s+(?:more|further)\s+(?:e-?mails?|messages?|msgs?|contact|calls?|texts?|spam|whats-?apps?)\b"),
    ("strong", "en-dont-want", r"\b(?:don'?t|do not|no longer)\s+(?:want|wish)\s+(?:to\s+(?:receive|get|hear)|any ?more|these|"
                               r"your\s+(?:e-?mails?|messages?))"),
    ("strong", "en-report-spam", r"\breport(?:ing)?\s+(?:you|this|it|your\s+\w+)\s+(?:as|for|to)\s+(?:spam|junk|pdpc|the authorities)\b|"
                                 r"\bmark(?:ing)?\s+(?:you|this|it)\s+as\s+spam\b"),
    ("strong", "en-leave-alone", r"\bleave\s+(?:me|us)\s+alone\b|\bnot interested\W+(?:please\s+)?remove\b|\bdo not call registry\b|\bdnc registry\b"),
    ("weak", "en-off-the-list", r"\b(?:off|from|out of)\s+the\s+(?:[\w-]+\s+){0,2}?(?:list|database|distribution)\b"),
    ("weak", "en-neg+comm", r"\b(?:<EN_NEG>)\s+(?:<EN_COMM>)\b"),
    ("weak", "en-optout-word", r"unsubscrib\w*|\bopt(?:ed|ing)?[ -]?out\b|\bmailing list\b|\bspam\w*|\bpdpa\b|\bremove me\b"),
    # Malay
    ("strong", "ms-neg+comm+me/again", r"\b(?:<MS_NEG>)\s+(?:lagi\s+)?(?:<MS_COMM>)\b(?:\s+[^\s.,!?;]+){0,3}?\s+(?:<MS_ME>)\b"),
    ("strong", "ms-remove-me", r"\b(?:keluarkan|buang(?:kan)?|padam(?:kan)?|hapus(?:kan)?|remove|delete)\s+(?:\w+\s+)?"
                               r"(?:saya|kami|sy|nama|nombor|no\.?|emel|email|alamat emel)\b"),
    ("strong", "ms-from-list", r"\b(?:dari|daripada|drpd)\s+senarai\b"),
    ("strong", "ms-dont-want", r"\b(?:tak|tidak|x)\s+(?:nak|mahu|mau|ingin)\s+(?:terima|dapat|menerima)\s+(?:lagi\s+)?"
                               r"(?:e-?mel|email|mesej|msg|whatsapp|panggilan)"),
    ("weak", "ms-neg+comm", r"\b(?:<MS_NEG>)\s+(?:lagi\s+)?(?:<MS_COMM>)\b"),
    # Chinese
    ("strong", "zh-neg+comm+tail", r"(?:<ZH_NEG>)\s*(?:给我|給我|跟我|向我|对我|和我)?\s*(?:<ZH_COMM>)\s*(?:<ZH_TAIL>)"),
    ("strong", "zh-remove-from-list", r"从.{0,15}?(?:列表|名单|名單|通讯录|数据库|名册)(?:中|里|里面)?(?:删除|移除|去掉|除名|剔除)|"
                                      r"(?:删除|移除|删掉|去掉)我(?:的(?:邮箱|电邮|号码|電話|电话|资料|联系方式))?"),
    ("strong", "zh-unsubscribe-request", r"(?:请|我要|要|帮我|麻烦|請)\s*(?:退订|取消订阅|退訂)|^\W*(?:退订|取消订阅|退訂|td)\W*$"),
    ("weak", "zh-neg+comm", r"(?:<ZH_NEG>)\s*(?:给我|給我|跟我|向我|对我|和我)?\s*(?:<ZH_COMM>)"),
    ("weak", "zh-optout-word", r"退订|取消订阅|退訂|垃圾(?:邮件|信息|短信)|骚扰|騷擾"),
    # Hindi
    ("strong", "hi-comm+neg+verb", r"\b(?:<HI_COMM>)\s+(?:(?:ya|or|aur|\w+)\s+(?:<HI_COMM>)\s+)?(?:<HI_NEG>)\s+(?:<HI_VERB>)\b"),
    ("strong", "hi-comm+band", r"\b(?:<HI_COMM>)\s+(?:\w+\s+)?bandh?\s+(?:karo|kar do|kijiye|karein|kar dijiye|karna|kar dena)\b"),
    ("strong", "hi-list+remove", r"\b(?:list|suchi|database)\s+(?:se|me se|mein se)\s+(?:hata\w*|remove\w*|nikaa?l\w*)"),
    ("strong", "hi-dont-disturb", r"\b(?:pareshaa?n|disturb|tang)\s+(?:mat|na|mt)\s+(?:karo|kijiye|karein|karna)\b"),
    ("strong", "hi-d-comm+neg", r"(?:<HI_D_COMM>)\s*(?:\S+\s+)?(?:मत|न|ना|नहीं)\s+(?:भेज|कर|कीज)\S*|(?:<HI_D_COMM>)\s+बंद\s+कर\S*"),
    ("strong", "hi-d-list+remove", r"(?:सूची|लिस्ट)\s+से\s+(?:हटा|निकाल)\S*|मुझे\s+(?:\S+\s+){0,3}?हटा\s*(?:दें|दो|दीजिए|दीजिये)"),
    ("weak", "hi-neg+send", r"\b(?:<HI_NEG>)\s+bhej\w*|(?:मत|न)\s+भेज\S*|\bband\s+karo\b|बंद\s+करो"),
    # Tamil
    ("strong", "ta-comm+send+neg", r"(?:<TA_COMM>)\s+(?:\S+\s+)?(?:அனுப்ப|அனுப்பவோ|கொள்ள|செய்ய|பண்ண)\s*(?:வேண்டாம்|வேணாம்|கூடாது)|"
                                   r"(?:<TA_COMM>)\s+(?:\S+\s+)?அனுப்பாத\S*"),
    ("strong", "ta-list+remove", r"பட்டியலி(?:ல்|லி)\s*(?:இருந்து|ருந்து)\s*நீக்க\S*|என்னை\s+(?:\S+\s+){0,4}?நீக்க\S*|"
                                 r"(?:அனுப்புவதை|அழைப்பதை)\s*நிறுத்து\S*"),
    ("strong", "ta-r-comm+verb+neg", r"\b(?:<TA_R_COMM>)\W*(?:\w+\s+)?(?:<TA_R_VERB>)\s*(?:<TA_R_NEG>)\b|"
                                     r"\b(?:<TA_R_COMM>)\W*(?:\w+\s+)?(?:anupp?a+|pann?a+)(?:th|dh)(?:ee|e|i)(?:ngal?|ngo|ga)?\b"),
    ("strong", "ta-r-list+remove", r"\blist\W*(?:la|le|il|lla)\s+(?:irundhu|irunthu|iruntu|irundu)\s+(?:remove|neekk|nikk|edu)\w*"),
    ("weak", "ta-send+neg", r"\b(?:<TA_R_VERB>)\s*(?:<TA_R_NEG>)\b|\banupp?a+(?:th|dh)(?:ee|e|i)\w*|அனுப்ப\s*வேண்டாம்|அனுப்பாத\S*|நிறுத்து\S*"),
]
_CLAUSE = re.compile(r"[.!?;,。，！？；\n]")


def _compile_unsub(variants: bool) -> tuple[list[tuple[str, str, re.Pattern]], re.Pattern]:
    def alt(m: re.Match) -> str:
        base, extra = UNSUB_TOKENS[m.group(1)]
        return "|".join(base + (extra if variants else []))
    pats = [(lvl, name, re.compile(re.sub(r"<([A-Z_]+)>", alt, p), re.I)) for lvl, name, p in UNSUB_PATTERNS]
    return pats, re.compile(re.sub(r"<([A-Z_]+)>", alt, "<DOC>"), re.I)


_UNSUB = {True: _compile_unsub(True), False: _compile_unsub(False)}


def _clause(text: str, start: int, end: int) -> str:
    left = max((m.end() for m in _CLAUSE.finditer(text, 0, start)), default=0)
    nxt = _CLAUSE.search(text, end)
    return text[left:nxt.start() if nxt else len(text)]


def opt_out(text: str, variants: bool = True) -> tuple[str, str, str]:
    """('strong'|'weak'|'', construct, matched text) for the strongest opt-out signal in `text`."""
    t = re.sub(r"\s+", " ", mc.norm(text).replace("\u2019", "'").replace("\u2018", "'"))
    pats, doc = _UNSUB[variants]
    best: tuple[int, str, str] = (0, "", "")
    for lvl, name, rx in pats:
        for m in rx.finditer(t):
            score = 2 if lvl == "strong" else 1
            if ("comm" in name or "send" in name) and doc.search(_clause(t, m.start(), m.end())):
                score -= 1  # scoped to a document: "don't send the invoice yet"
            if score > best[0]:
                best = (score, name, m.group(0))
            if best[0] == 2:
                return "strong", best[1], best[2]
    return ({2: "strong", 1: "weak"}.get(best[0], ""), best[1], best[2])


# (class, rule name, pattern). Order matters.
RULES: list[tuple[str, str, re.Pattern]] = [
    ("bounce", "delivery-failure", _rx(
        r"delivery (status notification|has failed|failed|incomplete)", r"undeliver(able|ed)",
        r"mail delivery (subsystem|failed)", r"address (couldn'?t|could not|was not) be found",
        r"(user|mailbox|recipient) (unknown|not found|unavailable|does not exist)", r"\b55\d[ -]\d\.\d\.\d",
        r"message (was not|wasn'?t|could not be) delivered", r"no such user", r"mailer-daemon",
        r"permanent(ly)? (error|failure)")),
    ("out_of_office", "auto-reply", _rx(
        r"out of (the )?office", r"\bOOO\b", r"on (annual |medical |maternity |paternity )?leave",
        r"away from (my|the) (desk|office)", r"automatic reply", r"auto[- ]?reply",
        r"(limited|no) access to (my )?e-?mail", r"(i am|i'm|currently) (travell?ing|away|on holiday|on vacation)",
        r"will (be )?(back|return)(ing)? (on|by|to the office)", r"back in the office", r"return(ing)? on \w+",
        r"for urgent (matters|issues|enquiries)", r"responses? (will be|may be) delayed")),
    ("wrong_person", "not-me", _rx(
        r"(no longer|not) (with|at|working (at|for|with)) (the company|\w+)", r"(has|have) left (the company|\w+)",
        r"(i'?m|i am) not the (right|best|correct|relevant) (person|contact)", r"wrong (person|contact|email|department)",
        r"(not|isn'?t) (my|in my) (area|department|remit|role|responsibility)",
        r"(don'?t|do not) (handle|deal with|look after|manage) (this|that|it|IT)",
        r"(i'?m|i am) not (involved|responsible|in charge)", r"moved (on|to another (role|company))",
        r"(no|not an?) (decision|say) (maker|in this)", r"retired")),
    ("referral", "redirect", _rx(
        r"(please |kindly )?(contact|reach out to|speak (to|with)|talk to|email|write to|get in touch with|try) "
        r"(my|our|the) (colleague|IT|ops|operations|admin|finance|procurement|office manager|manager|director|"
        r"partner|boss|team|head)",
        r"(cc'?d|cc-ing|copying|copied|looping in|loop in|introduc(e|ing)|forwarded (this|your email) to)",
        r"(is|would be) the (right|best|better) (person|contact)", r"(handles|looks after|manages|is in charge of) (our|the|this|IT)",
        r"you (should|could|may want to) (contact|speak|talk|email|reach)", r"(his|her|their) (email|contact|number) is",
        r"[\w.+-]+@[\w-]+\.[\w.]+")),
    ("meeting_request", "propose-time", _rx(
        r"(free|available|around|works?) (on |this |next )?(mon|tue|wed|thu|fri)\w*",
        r"(mon|tue|wed|thu|fri)\w*,? (at |@ )?\d{1,2}(:\d{2})?\s?(am|pm)?\b", r"\b\d{1,2}(:\d{2})?\s?(am|pm)\b",
        r"\b\d{1,2}:\d{2}\b", r"(book|schedule|set up|arrange|fix) (a |the )?(call|meeting|time|slot|demo|chat|zoom|teams)",
        r"(send|share) (me |us )?(a |an |your )?(calendar|invite|meeting link|zoom|teams link|calendly)",
        r"let'?s (meet|talk|speak|chat|catch up|do (a|the) call)", r"(happy|glad|keen) to (meet|hop on|jump on|have a call|chat)",
        r"come (by|over|down) (to )?(our|the) (office|clinic|outlet|centre|center|site)",
        r"what (time|day)s? (works|suits|is good)", r"when (are you|can you) (free|available)",
        r"(call|ring) me (on|at|tomorrow|today|this)")),
    ("not_now", "later", _rx(
        r"not (right )?now", r"(maybe|perhaps|try|check|circle|come|get) back (to me |with me |in touch )?"
        r"(in|after|next|later|around|early|end of)",
        r"(next|in the new|in a few) (year|quarter|month|financial year|fy|budget)", r"\bq[1-4]\b", r"early \d{4}|in \d{4}",
        r"not (a )?(priority|the right time|now)", r"(revisit|reconnect|re-?visit|touch base) (later|in|next|after)",
        r"(too )?busy (at the moment|right now|now|with)", r"after (cny|chinese new year|hari raya|deepavali|diwali|the holidays|our move|the move|year[- ]end)",
        r"(no|not any) (budget|plans?) (this|for now|at the moment|right now)", r"(timing|time) (isn'?t|is not) right",
        r"(keep|have) (me|us|my details) on (file|record)", r"(maybe|perhaps) (later|another time)",
        r"\b(on hold|put (this|it) on hold|pause)\b", r"reach out (again )?(in|next|after)")),
    ("objection", "pushback", _rx(
        r"(already|currently) (have|has|use|using|work with|working with|signed|got|on)",
        r"(too )?(expensive|pricey|costly|over budget)", r"(price|cost|budget|fees?) (is|are|seems?) (too )?(high|steep)",
        r"(happy|satisfied|fine|ok|okay) with (our|the) (current|existing)", r"in-?house (it|team|guy)",
        r"(locked|tied) (in|into)", r"(contract|agreement) (with|runs|until|till|ends)", r"(don'?t|do not|doesn'?t) (need|see the need|require)",
        r"(we'?re|we are) (too )?small", r"(how|why) (are|is) you(r)? (different|better|cheaper)",
        r"(never|not) (heard of|familiar with) (you|your company)", r"(security|data|pdpa) (concerns?|worried|worries)",
        r"(our|my) (nephew|son|friend|cousin|vendor|it guy) (handles|does|takes care)",
        r"what makes you", r"(cheaper|lower) (price|quote|elsewhere)", r"(sounds|seems) like (a )?(lot|overkill)",
        r"not (convinced|sure (it|this|that) (is|would be) (worth|needed|relevant)|interested)", r"no need")),
    ("interested", "positive", _rx(
        r"(sounds|looks) (good|great|interesting|useful|relevant)", r"(tell|send|share) (me|us) more",
        r"(more|further) (info|information|details)", r"(interested|keen|curious)\b", r"(pricing|price list|quote|quotation|proposal|brochure)",
        r"(how much|what does it cost|what would it cost|what'?s the (cost|price))", r"(yes|sure|ok|okay),? (please|let'?s|happy|go ahead|that would)",
        r"(happy|open) to (learn|hear|explore|discuss|look)", r"good timing", r"(could|can) you (send|share|explain|walk)",
        r"what (would|does) (that|this|it) (involve|look like|include)", r"we'?re (looking|exploring|considering)")),
]


def classify(text: str, variants: bool = True) -> dict:
    t = re.sub(r"\s+", " ", mc.norm(text))
    hits: dict[str, list[str]] = defaultdict(list)
    for cls, rule, rx in RULES:
        m = rx.search(t)
        if m:
            hits[cls].append(m.group(0))
    level, construct, matched = opt_out(t, variants)
    # Order: a bounce is a machine reply (it may quote our own unsubscribe line); then any opt-out
    # signal, strong or weak, beats every other class (rule 2: never miss one).
    if "bounce" not in hits and level:
        cls = "unsubscribe" if level == "strong" else "unsubscribe_suspected"
        return {"class": cls, "confidence": 0.9 if level == "strong" else 0.5, "matched": matched,
                "rule": construct, "also": sorted(hits)}
    for cls, _, _ in RULES:
        if cls in hits:
            # interested + objection together ("sounds good but we already have...") -> objection (cautious)
            n = len(hits) + (1 if level else 0)
            also = sorted(k for k in hits if k != cls) + (["unsubscribe_suspected"] if level else [])
            return {"class": cls, "confidence": 0.9 if n == 1 else 0.7, "matched": hits[cls][0], "also": also}
    return {"class": "not_now", "confidence": 0.4, "matched": "", "also": []}


def evaluate_unsub(rows: list[dict], variants: bool = True) -> dict:
    """Opt-out gate on a CSV with `lang,text,label` (label unsubscribe | not_unsubscribe).

    Recall counts `unsubscribe` OR `unsubscribe_suspected` as blocked (target 100%); on the
    not_unsubscribe rows, full `unsubscribe` (target 0) and `unsubscribe_suspected` are counted apart."""
    per: dict[str, Counter] = defaultdict(Counter)
    missed, false_full, suspected = [], [], []
    for i, row in enumerate(rows, 2):
        lang, gold = mc.norm(row.get("lang")) or "?", mc.norm(row.get("label"))
        pred = classify(row.get("text", ""), variants)["class"]
        c = per[lang]
        if gold == "unsubscribe":
            c["positives"] += 1
            if pred in ("unsubscribe", "unsubscribe_suspected"):
                c["blocked"] += 1
                c["suspected_only"] += pred == "unsubscribe_suspected"
            else:
                missed.append(f"line {i} ({lang}) -> {pred}")
        else:
            c["negatives"] += 1
            if pred == "unsubscribe":
                c["false_unsubscribe"] += 1
                false_full.append(f"line {i} ({lang})")
            elif pred == "unsubscribe_suspected":
                c["false_suspected"] += 1
                suspected.append(f"line {i} ({lang})")
    tot = sum(per.values(), Counter())
    return {"n": len(rows), "positives": tot["positives"], "blocked": tot["blocked"],
            "recall": round(tot["blocked"] / tot["positives"], 4) if tot["positives"] else None,
            "false_unsubscribe": tot["false_unsubscribe"], "false_suspected": tot["false_suspected"],
            "by_lang": {k: dict(v) for k, v in sorted(per.items())},
            "missed": missed, "false_unsubscribe_rows": false_full, "false_suspected_rows": suspected}


def evaluate(rows: list[dict]) -> dict:
    conf: dict[str, Counter] = defaultdict(Counter)
    wrong = []
    for row in rows:
        gold = mc.norm(row.get("label"))
        pred = classify(row.get("text", ""))["class"]
        conf[gold][pred] += 1
        if gold != pred:
            wrong.append({"id": row.get("id"), "label": gold, "predicted": pred, "text": row.get("text", "")[:120]})
    n = len(rows)
    correct = n - len(wrong)
    return {"n": n, "correct": correct, "accuracy": round(correct / n, 4) if n else None,
            "confusion": {g: dict(c) for g, c in sorted(conf.items())}, "wrong": wrong}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Classify an inbound reply into one of the 9 reply classes, "
                                             "or score a labelled CSV (id,market,lang,text,label).")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--text", help="reply text ('-' for stdin)")
    g.add_argument("--csv", help="labelled CSV to evaluate")
    g.add_argument("--unsub-csv", help="opt-out gate: CSV lang,text,label (unsubscribe | not_unsubscribe), "
                                       "e.g. evals/labeled_unsubscribe.csv; exit 1 if recall < 100%% "
                                       "or any full unsubscribe on a not_unsubscribe row")
    ap.add_argument("--no-variants", action="store_true",
                    help="with --unsub-csv: drop the non-standard spellings (typos, SMS forms) from the rules")
    ap.add_argument("-v", "--verbose", action="store_true", help="with --csv: list every miss")
    args = ap.parse_args(argv)
    mc.setup_stdout()
    if args.text is not None:
        text = sys.stdin.read() if args.text == "-" else args.text
        print(json.dumps(classify(text), ensure_ascii=False))
        return 0
    if args.unsub_csv:
        path = Path(args.unsub_csv)
        res = evaluate_unsub(mc.read_csv(path if path.is_absolute() else mc.repo_root() / path),
                             variants=not args.no_variants)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res["recall"] == 1 and res["false_unsubscribe"] == 0 else 1
    path = Path(args.csv)
    rows = mc.read_csv(path if path.is_absolute() else mc.repo_root() / path)
    res = evaluate(rows)
    if not args.verbose:
        res["wrong"] = [w["id"] for w in res["wrong"]]
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
