"""Approved site catalog scopes used by the existing six-per-day collector.

A scope is the publisher's visible catalog at its exact entry, not the entire site.
HTML scope pagination follows only that catalog's published same-scope page links.
"""

from ai_actuarial.collection_catalog import Scope
from ai_actuarial.source_portals import SIA_FAC_URLS

BODY = "//body"

# Exact, separately enrolled components only. These do not change catalog Scope identity
# or authorize visits. PDF checks always expand to every page of the observed edition.
RIGHTS_CHECKLISTS = {
    ("cambridge", "cambridge-core-article/1", "article-page"): (
        "document",
        "body",
        "footer",
        "fields",
        "article",
        "license-link",
    ),
    ("arxiv", "arxiv-manual/1", "article-page"): ("document", "body", "footer", "fields"),
    ("arxiv", "arxiv-manual/1", "attachment"): ("document", "page:1"),
    ("iaa", "synthetic-papers/1", "article-page"): ("document", "body", "footer"),
    ("iaa", "synthetic-papers/1", "attachment"): ("document", "page:1"),
}
PDF = r"\.pdf$"
# Older programmes are HTML. Do not treat ZIP/RAR code bundles as documents.
SIA_FAC_ENTRIES = (
    r"^/(?:corsi|materiale)/.+\.(?:pdf|pptx?|xlsx?|docx?)$" r"|^/corsi/corso_\d{2}-\d{2}_FAC\.htm$"
)
SOA_REPORTS = r"^/resources/research-reports/[^/]"
SOA_PDF = r"^/globalassets/assets/files/(?:resources|research)/.*\.pdf$"
SOA_BULLETIN = Scope(
    "https://www.soa.org/resources/research-reports/2025/research-ai-bulletin/",
    SOA_PDF,
    shared=True,
)
CIA_PUBLICATIONS = Scope(
    "https://www.cia-ica.ca/wp-json/wp/v2/publication?_fields=id,link,title,modified_gmt&page=1&per_page=100",
    r"^/publications/\d",
    format="wordpress",
    shared=True,
)
IABA_PUBLIC_PDFS = (
    r"^https://(?:www\.)?blackactuaries\.org/wp-content/uploads/\d{4}/\d{2}/"
    r"(?:voices-of-iaba|(?:iaba[-_])?(?:\d{4}[-_])?annual[-_]meeting)[^/?#]*\.pdf$"
)
IABA_FILES = (
    r"^https://(?:www\.)?blackactuaries\.org/resource/resmgr/(?:docs/|iaba_presentations_)"
    r"|^https://cdn\.ymaws\.com/www\.blackactuaries\.org/resource/resmgr/(?:docs/|iaba_presentations_)"
)
EAA_TRAINING = (
    r"^/en/continuing-education/(?:upcoming-trainings/detail/[^/]+|"
    r"convention-a/|certificates/|e-learning/)|^/(?:content/EAA|fileadmin|Documents)/.*\.pdf$"
)
FRANCE_DOCUMENT_LINK = (
    r"^https://www\.institutdesactuaires\.com/global/gene/link\.php\?"
    r"(?=(?:[^&#]*&)*fg=1(?:&|$))"
    r"(?=(?:[^&#]*&)*doc_id=0*(?:[2-9]|[1-9][0-9]+)(?:&|$))"
)

CAS_GRANTS = Scope(
    "https://www.casact.org/taxonomy/term/53",
    r"^/article/[^/]*grant[^/]*/?$",
)

# Locale applies to the catalog. A translated edition retains its own unverified identity.
SITE_SKILLS: dict[str, tuple[str, tuple[Scope, ...]]] = {
    "iaa": ("en,fr", (Scope("https://actuaries.org/publications/papers/", r"^/paper/[^/]+/?$"),)),
    "iaba": (
        "en",
        (
            Scope(
                "https://www.blackactuaries.org/annual-meeting/",
                r"^/events/[^/]*annual-meeting/?$",
                "//*[@id='content']",
                attachments=IABA_FILES,
            ),
            Scope(
                "https://www.blackactuaries.org/voices-of-iaba/",
                r"^/voices-of-iaba/(?!page/)[a-z0-9-]+/?$",
                "//*[@id='content']",
                attachments=IABA_PUBLIC_PDFS,
            ),
            Scope(
                "https://www.blackactuaries.org/events-calendar/",
                r"^/events/[^/]*(?:annual-meeting|webinar|workshop|seminar|conference|"
                r"professional-development|coffee-conversations)[^/]*/?$",
                "//*[@id='content']",
                attachments=IABA_PUBLIC_PDFS,
            ),
            Scope(
                "https://cdn.ymaws.com/www.blackactuaries.org/resource/resmgr/iaba_presentations_2022/applications_of_data_science.pdf",
                r"\.pdf$",
                format="file",
                title="Data Science Applications in Actuarial Work, Underwriting, and Claims",
                source_url="https://www.blackactuaries.org/mpage/2022MeetingPresentations",
            ),
            Scope(
                "https://www.blackactuaries.org/wp-content/uploads/2026/07/Voices-of-IABA-Vol.1.2.pdf",
                r"\.pdf$",
                format="file",
                title="Voices of IABA, Volume 1.2",
            ),
        ),
    ),
    "soa": (
        "en,zh",
        (
            Scope(
                "https://www.soa.org/research/topics/artificial-intelligence-topic-landing/",
                SOA_REPORTS,
            ),
            SOA_BULLETIN,
        ),
    ),
    "soa-ai-topic-landing": (
        "en",
        (
            Scope("https://www.soa.org/programs/ai-resources/", SOA_REPORTS + "|" + SOA_PDF, BODY),
            SOA_BULLETIN,
        ),
    ),
    "soa-ai-bulletin-focused": (
        "en,zh",
        (
            Scope(
                "https://www.soa.org/research/topics/artificial-intelligence-res-report-list/",
                SOA_REPORTS,
            ),
            SOA_BULLETIN,
        ),
    ),
    "cas": (
        "en",
        (
            Scope(
                "https://www.casact.org/publications-research",
                r"^/article/(?:[^/]*(?:research|analysis|primer|actuarial-review)[^/]*)/?$",
            ),
            CAS_GRANTS,
            Scope(
                "https://forum.casact.org/sitemap.xml",
                r"^/article/[^/]+/?$",
                format="sitemap",
            ),
        ),
    ),
    "aaa": (
        "en",
        (
            Scope(
                "https://actuary.org/resource-center/",
                r"^/resources/[^/]+/?$|^/wp-content/uploads/.*\.pdf$",
                page_query_key="gp",
            ),
        ),
    ),
    "cia-ica": (
        "en,fr",
        (
            CIA_PUBLICATIONS,
            Scope(
                "https://www.cia-ica.ca/wp-json/wp/v2/news?_fields=id,link,title,modified_gmt&page=1&per_page=100",
                r"^/(?:news|fr/nouvelles)/[^/]+/?$",
                format="wordpress",
            ),
        ),
    ),
    "cia-research-publications": ("en,fr", (CIA_PUBLICATIONS,)),
    "cca": (
        "en",
        (
            Scope(
                "https://www.ccactuaries.org/professional-resources/papers",
                r"^/professional-resources/papers/[^/]|^/docs/.*\.(?:pdf|docx?)$",
            ),
            Scope(
                "https://www.ccactuaries.org/professional-resources/archives",
                r"^/docs/default-source/(?:professional-resources-documents|past-issues|meetings-and-education-documents)/.*\.pdf$",
            ),
        ),
    ),
    "aae": (
        "en",
        (
            Scope("https://actuary.eu/papers/", r"^/paper/|^/wp-content/uploads/.*\.pdf$", BODY),
            Scope(
                "https://actuary.eu/the-european-actuary-issues/",
                r"^/wp-content/uploads/.*\.pdf$|^/the-european-actuary-issues/[^/]",
                BODY,
            ),
        ),
    ),
    "eaa": (
        "en,de",
        (
            Scope("https://actuarial-academy.com/en/sitemap.xml", EAA_TRAINING, format="sitemap"),
            Scope(
                "https://actuarial-academy.com/en/continuing-education/upcoming-trainings/detail/eaa-e-conference-on-data-science-data-ethics-e0600/",
                EAA_TRAINING,
                BODY,
            ),
            Scope(
                "https://actuarial-academy.com/en/continuing-education/convention-a/",
                EAA_TRAINING,
                BODY,
                attachments=r"^https://actuview\.com/events/165/?$",
            ),
            Scope(
                "https://actuarial-academy.com/content/EAA/PDF/ADS/EAA_Certificate_in_Actuarial_Data_Science_Learning_Objectives_Long.pdf",
                PDF,
                format="file",
                title="EAA Certificate in Actuarial Data Science — Learning Objectives",
            ),
        ),
    ),
    "ifoa-uk": (
        "en",
        (
            Scope(
                "https://actuaries.org.uk/insight/journals-and-research-publications/",
                r"^/insight/journals-and-research-publications/[^/]|^/media/.*\.pdf$",
            ),
            Scope(
                "https://actuaries.org.uk/standards/standards-and-guidance/",
                r"^/standards/standards-and-guidance/[^/]|^/media/.*\.pdf$",
            ),
        ),
    ),
    "france": (
        "fr",
        (
            Scope(
                "https://www.institutdesactuaires.com/se-documenter/memoires/memoires-d-actuariat-4651",
                r"^/se-documenter/memoires/[^/]+-\d+$",
                BODY,
                attachments=FRANCE_DOCUMENT_LINK,
            ),
            Scope(
                "https://www.institutdesactuaires.com/se-documenter/supports-des-presentations-39",
                r"^/se-documenter/supports-des-presentations/|\.pdf$",
                BODY,
                attachments=FRANCE_DOCUMENT_LINK,
            ),
        ),
    ),
    "dav": (
        "de,en",
        (
            Scope(
                "https://aktuar.de/de/specialised_xml/sitemap.xml",
                r"(?:fach|wissen|paper|magazin|publik)",
                format="sitemap",
            ),
            Scope(
                "https://aktuar.de/en/sitemap.xml",
                r"(?:knowledge|publication|professional|paper|magazine|research)",
                format="sitemap",
            ),
        ),
    ),
    "swiss-association-of-actuaries": (
        "de,fr,en,it",
        (
            Scope("https://www.actuaries.ch/de/download", PDF, BODY, format="swiss"),
            Scope("https://www.actuaries.ch/fr/download", PDF, BODY, format="swiss"),
            Scope("https://www.actuaries.ch/en/download", PDF, BODY, format="swiss"),
            Scope("https://www.actuaries.ch/it/download", PDF, BODY, format="swiss"),
        ),
    ),
    "italy": (
        "it",
        (
            Scope(
                "https://ordineattuari.it/articoli/news/",
                r"^/articoli/news/(?:\d{4}/\d{1,2}/)?[^/]+/?$",
                BODY,
                page_window=3,
            ),
            Scope(
                "https://ordineattuari.it/linee-guida/documenti-tecnici/",
                r"^/(?:media/|documenti/sezioni-statiche/linee-guida/documenti-tecnici/[^/])",
                "//*[starts-with(@id, 'documentTreeView-')]",
            ),
            Scope("https://ordineattuari.it/pubblicazioni/", r"^/pubblicazioni/\d{4}/", BODY),
        ),
    ),
    "sia-italy": ("it", tuple(Scope(url, SIA_FAC_ENTRIES, BODY) for url in SIA_FAC_URLS)),
    "spain": (
        "es",
        (
            Scope(
                "https://actuarios.org/sitemap_index.xml",
                r"^/(?:document|publicaciones|estudios|revista)/[^/]|\.pdf$",
                format="sitemap",
            ),
        ),
    ),
    "australia": (
        "en",
        (
            Scope(
                "https://www.actuaries.asn.au/research-analysis/thought-leadership",
                r"^/research-analysis/thought-leadership/[^/]",
                BODY,
            ),
        ),
    ),
    "iai": (
        "en",
        (
            Scope(
                "https://actuariesindia.org/magazine",
                r"^/(?:magazine/[^/]|sites/default/files/.*\.pdf$)",
                BODY,
            ),
            Scope(
                "https://actuariesindia.org/actuarial-practice-standards",
                r"^/(?:actuarial-practice-standards/[^/]|sites/default/files/.*\.pdf$)",
                BODY,
            ),
        ),
    ),
    "iaj": (
        "ja,en",
        (
            Scope(
                "https://www.actuaries.jp/lib/IT_ronbun/index.html",
                r"^/lib/IT_ronbun/|\.pdf$",
                BODY,
            ),
            Scope(
                "https://www.actuaries.jp/lib/y_ronbun/index.html", r"^/lib/y_ronbun/|\.pdf$", BODY
            ),
        ),
    ),
    "institute-of-actuaries-of": (
        "ko",
        (
            Scope(
                "https://www.actuary.or.kr/regulation/report.do",
                r"^/regulation/[^/]+\.do$|\.pdf$",
                BODY,
            ),
        ),
    ),
    "aict": (
        "zh,en",
        (
            Scope("https://www.airc.org.tw/rule/201", r"^/re/pdf/.*\.pdf$", BODY),
            Scope("https://www.airc.org.tw/rule/202", r"^/re/pdf/.*\.pdf$", BODY),
        ),
    ),
    "caa": (
        "zh",
        (
            Scope(
                "https://www.e-caa.org.cn/systemNews/getNewsInfo/index?newsType=12&page=1",
                r"^/systemNews/show(?:NewsContent)?/|\.pdf$",
                format="caa",
            ),
        ),
    ),
    "ashk": (
        "en,zh",
        (
            Scope(
                "https://www.actuaries.org.hk/pages/22/Actuarial%20Guidance%20Notes",
                r"^/(?:download|uploads?)/[^/]|\.pdf$",
                BODY,
            ),
        ),
    ),
    "assa": (
        "en",
        (
            Scope(
                "https://www.actuarialsociety.org.za/sa-actuarial-journal/",
                r"^/sa-actuarial-journal/[^/]|^/download/|^/wp-content/uploads/.*\.pdf$",
                BODY,
            ),
            Scope(
                "https://www.actuarialsociety.org.za/public-benefits-research/",
                r"^/public-benefits-research/[^/]|^/download/|^/wp-content/uploads/.*\.pdf$",
                BODY,
            ),
        ),
    ),
    "task": ("en", (Scope("https://www.actuarieskenya.or.ke/resources", r"\.(?:pdf|pptx?)$"),)),
    "ama": (
        "fr,en,ar",
        (
            Scope(
                "https://www.ama.ma/en/documents/",
                r"^/en/documents/[^/]|\.pdf$",
                "//*[contains(@class, 'main-content')]",
                attachments=r"^https://www\.ama\.ma/global/gene/link\.php\?[^#]*doc_id=",
            ),
        ),
    ),
    "iba-brazil": (
        "pt",
        (
            Scope(
                "https://atuarios.org.br/wp-json/wp/v2/posts?_fields=id,link,title,modified_gmt&page=1&per_page=100",
                r"^/(?:[^/]+/?)$",
                format="wordpress",
            ),
        ),
    ),
    "aca-colombia": (
        "es",
        (
            Scope(
                "https://actuarios.org.co/wp-sitemap.xml",
                r"^/(?:publicacion(?:es)?|estudios|programa|investigacion|noticias)/[^/]|\.pdf$",
                format="sitemap",
            ),
        ),
    ),
    "conac-mexico": (
        "es",
        (
            Scope(
                "https://www.conacmexico.org.mx/publicaciones-y-recursos",
                r"^/(?:publicaciones-y-recursos|revista)[^/]+/?$|^/s/.*\.pdf$",
            ),
            Scope("https://www.conacmexico.org.mx/normatividad", r"^/s/.*\.pdf$"),
        ),
    ),
}
