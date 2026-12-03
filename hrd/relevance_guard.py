"""Context gates: personnel vocabulary alone does not establish an HR topic."""
import re

LEGAL = re.compile(
    r'трудов\w*\s+(?:кодекс|договор|прав|закон|спор|инспекц|гаранти|отношен)|\bтк\s*рф\b|'
    r'охран\w*\s+труда|\bмрот\b|сверхуроч|выходн\w*\s+пособ|'
    r'незаконн\w*\s+увольнен|увольнен\w*.{0,55}незакон|восстанов\w*.{0,35}работ|'
    r'процедур\w*.{0,25}увольнен|коллективн\w*\s+договор|'
    r'employment\s+(?:law|rights|contract|tribunal)|labou?r\s+law|wrongful\s+(?:termination|dismissal)|'
    r'unfair\s+dismissal|minimum\s+wage|\bflsa\b|\beeoc\b|'
    r'совместител|командиров|больничн|декрет|оплачиваем\w*\s+отпуск|'
    r'рабоч\w*\s+врем|производственн\w*\s+травм|\bроструд\b|'
    r'trade\s+union|union\s+membership|severance|whistleblow|\btupe\b|'
    r'\btribunal\b|discrimination\s+claim|maternity\s+discrimination', re.I)
WORKER = re.compile(r'работник|работодател|сотрудник|персонал|employee|employer|worker', re.I)
RIGHTS = re.compile(r'\bправ[ао]\b|обязанност\w*\s+работодател|договор|гаранти|компенсац|отпуск|overtime|rights|entitle|contract|tribunal', re.I)
POLITICAL_OFFICE = re.compile(r'президент|министр|губернатор|чиновник|полици|администраци|president|minister|police|governor', re.I)
POLITICAL_EVENT = re.compile(r'отставк|прослуш|скандал|арест|покушен|госизмен|государственн\w*\s+измен|взятк|wiretap|scandal|treason|arrest|assassination', re.I)
DISMISSAL = re.compile(r'увольн|отставк|освобод\w*.{0,45}должност|sack|dismiss|fired|resign', re.I)
BUSINESS = re.compile(r'компани|предприяти|завод|корпорац|бизнес|company|companies|corporation|factory', re.I)
LAYOFF = re.compile(r'массов\w*.{0,40}увольнен|сократ\w*.{0,40}(?:штат|сотрудник|работник)|увол\w*\s+\d+\s+(?:сотрудник|работник)|layoffs?|job\s+cuts', re.I)

def labor_law_evidence(text):
    return bool(LEGAL.search(text) or (WORKER.search(text) and RIGHTS.search(text)))

def off_topic_reason(title, body):
    text = title + '. ' + body
    if (DISMISSAL.search(title) and POLITICAL_OFFICE.search(text)
            and POLITICAL_EVENT.search(text) and not LEGAL.search(text)):
        return 'политическая отставка или скандал без трудового и HR-контекста'
    return None

def business_layoff(text):
    return bool(BUSINESS.search(text) and LAYOFF.search(text))
