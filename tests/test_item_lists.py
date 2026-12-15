from backend.config import Settings
from backend.embeddings import LocalEmbeddings
from backend.indexing.chunks import build_chunks
from backend.indexing.structure import build_structure
from backend.knowledge.library import split_display
from backend.parsing.ocr import char_boxes
from backend.parsing.sections import assemble_document


def ocr_pages(lines):
    """单页 OCR 行：x=80 为首行缩进，x=50 为折行续行。"""
    page = {'number': 1, 'width': 600, 'height': 2000, 'view_box': [0, 0, 600, 2000], 'ocr': True}
    page['blocks'] = [{'id': f'p1:b{i}', 'page': 1, 'kind': 'text', 'text': text,
                       'boxes': [[x, 300 + i * 30, 550, 320 + i * 30]] * len(text),
                       'confidence': .99, 'method': 'ocr', 'edge': False,
                       'bbox': [x, 300 + i * 30, 550, 320 + i * 30]}
                      for i, (x, text) in enumerate(lines)]
    return [page]


def wrap(text, width=30):
    """首行缩进（x=80），其余按宽度折行贴左边界（x=50）。"""
    return [(80 if i == 0 else 50, text[i:i + width]) for i in range(0, len(text), width)]


def build(lines):
    pages = ocr_pages(lines)
    parsed = assemble_document(pages, '')
    structure = build_structure(parsed['sections'], [], '采购办法', '采购办法.pdf')
    return structure, build_chunks(structure, [], pages, '采购办法',
                                   LocalEmbeddings(Settings().model_cache_dir))


def test_short_list_stays_one_chunk_with_cap():
    _, chunks = build([
        (80, '第十七条计划财务部门的主要职责包括：'),
        (80, '(一）负责政府采购预算的上报。'),
        (80, '(二）负责对采购预算进行审核。'),
        (80, '第十八条纪律检查部门负责监督。'),
    ])
    assert [c['content'] for c in chunks] == [
        '第十七条计划财务部门的主要职责包括：\n\n(一）负责政府采购预算的上报。\n\n(二）负责对采购预算进行审核。',
        '第十八条纪律检查部门负责监督。']


def test_long_list_splits_per_item_and_repeats_cap_without_highlighting_it():
    filler = '负责采购合同的归口管理包括法务审查流程审批以及合同范本制定' * 4
    structure, chunks = build([
        (80, '第十五条办公室的主要职责包括：'),
        *wrap('(一）' + filler + '。'),      # 首行折行、无标点，不能当小标题
        *wrap('(二）' + filler + '。'),
        *wrap('(三）' + filler + '。'),
        (80, '本条所列职责由办公室统一负责。'),  # 分点后的缩进段落不并入最后一项
    ])
    cap = '第十五条办公室的主要职责包括：\n'
    items = [c for c in chunks if c['content'].startswith(cap)]
    assert [c['content'][len(cap):len(cap) + 3] for c in items] == ['(一）', '(二）', '(三）']
    assert items[0]['content'] == cap + '(一）' + filler + '。'
    assert all(c['source']['article'] == '第十五条' and c['source']['chapter'] == '' for c in items)
    # 高亮只覆盖分点自身的行，帽句行（y=300）不在其中。
    assert all(r['y'] > 300 / 2000 for c in items for r in c['regions'])
    assert chunks[-1]['content'] == '本条所列职责由办公室统一负责。'
    assert not any(c['content'] == '第十五条办公室的主要职责包括：' for c in chunks)
    # 阅读单元里帽句只存一份。
    assert sum(u['content'].startswith('第十五条') for u in structure['units']) == 1
    # 切分预览把帽句作为上文与正文分开显示。
    units = {u['id']: u for u in structure['units']}
    assert split_display(items[1], units) == (cap.strip(), '(二）' + filler + '。')
    assert split_display(chunks[-1], units) == ('', '本条所列职责由办公室统一负责。')


def test_item_subtitle_and_indented_body_stay_in_item():
    body = '谈判小组由采购人代表和评审专家组成原则上应为三人以上单数其中评审专家不少于成员总数的三分之二'
    _, chunks = build([
        (80, '第六十二条 竞争性谈判'),
        (80, '(一）成立谈判小组'),
        *wrap(body * 4 + '。'),
        (80, '(二）发出谈判文件'),
        *wrap(body * 4 + '。'),
    ])
    assert chunks[0]['content'] == '第六十二条 竞争性谈判\n(一）成立谈判小组\n' + body * 4 + '。'
    assert chunks[1]['content'].startswith('第六十二条 竞争性谈判\n(二）发出谈判文件\n')


def test_colon_paragraph_before_heading_like_items_is_not_a_cap():
    sections = assemble_document(ocr_pages([
        (80, '各部门：现就有关事项通知如下：'),
        (80, '一、严控交通工具选择'),
        (80, '1.严格遵循等级标准。'),
    ]), '')['sections']
    assert not any(s['kind'] == 'item' for s in sections)


def test_ocr_char_boxes_skip_line_spaces():
    word = lambda text, x: (text, .9, [[x, 0], [x + 10, 0], [x + 10, 10], [x, 10]])
    boxes = char_boxes('（二） 询价单', [word('（二）', 0), word('询价单', 40)], 1, 1, (0, 0))
    assert boxes[3] is None and boxes[4] == [40, 0, 50, 10] and len(boxes) == 7
    assert char_boxes('询价单', [word('报价单', 0)], 1, 1, (0, 0)) == [None] * 3


def test_list_ends_at_unindented_paragraph_on_next_page():
    first, second = ocr_pages([
        (80, '第五条报销需提供以下材料：'),
        (80, '1.发票；'),
        (80, '2.行程单。'),
    ]), ocr_pages([(50, '出差人员应在返回后十日内报销。')])
    second[0]['number'] = 2
    for block in second[0]['blocks']:
        block['page'], block['id'] = 2, block['id'].replace('p1', 'p2')
    sections = assemble_document(first + second, '')['sections']
    items = [s for s in sections if s['kind'] == 'item']
    assert [s['content'] for s in items] == ['1.发票；', '2.行程单。']
    assert sections[-1]['content'] == '出差人员应在返回后十日内报销。'


def test_cited_article_number_at_line_start_does_not_split():
    """句中引用的“第九条”折行到行首时不另起条款（采购管理办法第八十条）。"""
    parsed = assemble_document(ocr_pages([
        (80, '第八十条依据《中华人民共和国政府采购法实施条例》'),
        (50, '第九条，院采购人员与供应商有下列利害关系之一的，应当'),
        (50, '回避。未回避的按院有关规定处理；构成犯罪的，移送司法'),
        (50, '机关依法追究刑事责任：'),
        (80, '（一）参加采购活动前3年内与供应商存在劳动关系。'),
        (80, '（二）参加采购活动前3年内担任供应商的董事、监事。'),
        (80, '第八十一条本办法所指办公用品采购范围，由办公室制定。'),
    ]), '')
    articles = [s for s in parsed['sections'] if s['kind'] == 'article']
    assert [s['title'] for s in articles] == ['第八十条', '第八十一条']
    assert articles[0]['content'].startswith(
        '第八十条依据《中华人民共和国政府采购法实施条例》第九条，院采购人员')
    items = [s for s in parsed['sections'] if s['kind'] == 'item']
    assert [s['cap_id'] for s in items] == [articles[0]['id']] * 2


def test_out_of_sequence_article_references_at_line_start_are_not_titles():
    parsed = assemble_document(ocr_pages([
        (80, '第十条采购需求按以下要求编制。'),
        (50, '第九条规定的情形除外。'),
        (50, '第三条第二款所列项目另行报批。'),
        (80, '第十一条采购文件由办公室归档。'),
    ]), '')
    assert [s['title'] for s in parsed['sections']] == ['第十条', '第十一条']


def test_article_numbers_out_of_sequence_are_citations_unless_indented():
    """条号不接着上一条递增且行首未缩进时是折行的引用；从第一条重新编号或首行缩进时仍是新条款。"""
    parsed = assemble_document(ocr_pages([
        (80, '第八十条采购人员与供应商有利害关系的，按'),
        (50, '第九条执行回避。'),
        (80, '第八十二条本办法自印发之日起施行。'),   # 跳号但首行缩进，仍是新条款
        (50, '第一条附件制度从第一条重新编号。'),
        (50, '第二条附件制度第二条。'),
    ]), '')
    assert [s['title'] for s in parsed['sections'] if s['kind'] == 'article'] == [
        '第八十条', '第八十二条', '第一条', '第二条']
    assert parsed['sections'][0]['content'] == '第八十条采购人员与供应商有利害关系的，按第九条执行回避。'


def test_annex_title_is_a_heading_not_merged_into_first_article():
    """附件正文开头的“附件：”和附件制度标题合成一个标题，第一条另起（内部委托实施办法第 2 页）。"""
    parsed = assemble_document(ocr_pages([
        (80, '第五条本通知自印发之日起施行。'),
        (50, '附件：'),
        (200, '中国工业互联网研究院内部委托实施办法'),
        (260, '（试行）'),
        (80, '第一条为加强中国工业互联网研究院（以下简称“院”）'),
        (50, '部门间业务合作，实现优势互补，制定本办法。'),
        (80, '第二条对于需求部门计划对外采购的工作内容，优先委托。'),
    ]), '')
    sections = [(s['kind'], s['title'], s['content']) for s in parsed['sections']]
    assert sections[1] == ('heading', '附件：', '附件： 中国工业互联网研究院内部委托实施办法（试行）')
    assert [title for kind, title, _ in sections if kind == 'article'] == ['第五条', '第一条', '第二条']
    structure = build_structure(parsed['sections'], [], '通知', '通知.pdf')
    chapters = [n['label'] for n in structure['nodes'] if n['kind'] == 'chapter']
    assert chapters == ['附件： 中国工业互联网研究院内部委托实施办法（试行）']


def test_annex_mark_alone_on_its_line_starts_annex_body_even_before_a_list():
    """冒号后没有文字即附件正文开头，即使下一行是编号表格名。"""
    parsed = assemble_document(ocr_pages([
        (80, '第五条本通知自印发之日起施行。'),
        (50, '附件：'),
        (80, '1.内部委托申请表'),
    ]), '')
    assert (parsed['sections'][1]['kind'], parsed['sections'][1]['content']) == ('heading', '附件：')


def test_annex_note_split_by_ocr_on_the_same_line_stays_annex_directory():
    """OCR 把同一行的“附件：”和“1.××表”拆成两块时仍是附件说明。"""
    pages = ocr_pages([
        (80, '第五条本通知自印发之日起施行。'),
        (50, '附件：'),
        (120, '1.内部委托申请表'),
        (120, '2.内部委托验收表'),
    ])
    blocks = pages[0]['blocks']
    blocks[2]['bbox'] = [120, blocks[1]['bbox'][1], 550, blocks[1]['bbox'][3]]
    parsed = assemble_document(pages, '')
    assert [s['kind'] for s in parsed['sections']].count('heading') == 0
    assert parsed['sections'][1]['title'] == '附件目录'


def test_notice_signature_mid_document_is_not_merged_with_annex_title():
    """印发通知第 1 页正文末尾右侧的署名和日期按位置认作落款，不与第 2 页附件标题拼成一段（博士后管理办法）。"""
    from backend.parsing.layout import classify_layout

    def page(number, lines):
        return {'number': number, 'width': 600, 'height': 2000, 'view_box': [0, 0, 600, 2000], 'ocr': True,
                'blocks': [{'id': f'p{number}:b{i}', 'page': number, 'kind': 'text', 'text': text,
                            'boxes': [None] * len(text), 'confidence': .99, 'method': 'ocr',
                            'edge': y > 1800, 'bbox': [x, y, x2, y + 20]}
                           for i, (x, x2, y, text) in enumerate(lines)]}

    pages = [
        page(1, [(80, 550, 260, '各部门：现将《博士后研究人员工作管理办法（试行）》印发给你们，'),
                 (50, 550, 300, '请认真贯彻落实。'),
                 (380, 540, 600, '中国工业互联网研究院'),
                 (400, 530, 640, '2023 年 7 月 5 日'),
                 (290, 310, 1900, '- 1 -')]),
        page(2, [(150, 450, 300, '中国工业互联网研究院博士后研究人员'),
                 (200, 400, 340, '工作管理办法（试行）'),
                 (250, 350, 400, '第一章 总则'),
                 (80, 550, 440, '第一条为规范我院博士后科研工作站管理工作，制定本办法。')]),
    ]
    parsed = assemble_document(pages, classify_layout(pages))
    contents = [s['content'] for s in parsed['sections']]
    assert not any('2023' in c for c in contents)
    assert '中国工业互联网研究院博士后研究人员工作管理办法（试行）' in contents
    assert {r['text'] for r in parsed['removed_lines']} >= {'中国工业互联网研究院', '2023 年 7 月 5 日'}


def test_right_side_short_lines_followed_by_more_body_are_not_a_signature():
    from backend.parsing.layout import classify_layout

    pages = [{'number': 1, 'width': 600, 'height': 2000, 'view_box': [0, 0, 600, 2000], 'ocr': True,
              'blocks': [{'id': f'p1:b{i}', 'page': 1, 'kind': 'text', 'text': text,
                          'boxes': [None] * len(text), 'confidence': .99, 'method': 'ocr',
                          'edge': False, 'bbox': [x, y, x2, y + 20]}
                         for i, (x, x2, y, text) in enumerate([
                             (80, 550, 300, '第三条申请材料按下列要求提交。'),
                             (380, 550, 340, '（右侧短注）'),
                             (80, 550, 380, '第四条材料由办公室归档。'),
                             (80, 550, 420, '第五条本办法自印发之日起施行。'),
                         ])]}]
    classify_layout(pages)
    assert all(b['kind'] == 'text' for b in pages[0]['blocks'])


def test_signature_after_annex_note_with_seal_and_contact_note():
    """扫描通知：正文 → 附件说明 → 右侧署名（印章压字）→ 附注（联系人）。印章上的字按颜色另行标出；
    署名按位置认作落款，附注单独成段，附件说明不再拼上署名、印章字和联系人（三类典型问题通知）。"""
    from backend.parsing.layout import classify_layout

    lines = [
        (80, 550, 300, '近期，审计署公开发布了审计结果，现予以转发。请认真组织传达，从中汲', 'text'),
        (50, 300, 330, '取教训，注意风险防范。', 'text'),
        (90, 330, 400, '附件：三类典型问题情况', 'text'),
        (420, 520, 430, '专业互联网研究', 'seal'),
        (380, 550, 460, '科技发展与国际合作处', 'text'),
        (420, 520, 480, '科技发展与国际合作处', 'seal'),
        (90, 480, 540, '(联系人及电话：郭淼18801446826)', 'text'),
    ]
    blocks = [{'id': f'p1:b{i}', 'page': 1, 'kind': kind, 'text': text, 'boxes': [None] * len(text),
               'confidence': .99, 'method': 'ocr', 'edge': False, 'bbox': [x, y, x2, y + 20]}
              for i, (x, x2, y, text, kind) in enumerate(lines)]
    for b in blocks:
        if b['kind'] == 'seal':
            b['excluded_reason'] = '红色印章或版头文字（按颜色识别），原页保留'
    pages = [{'number': 1, 'width': 600, 'height': 2000, 'view_box': [0, 0, 600, 2000], 'ocr': True,
              'blocks': blocks}]
    parsed = assemble_document(pages, classify_layout(pages))
    contents = [s['content'] for s in parsed['sections']]
    assert '附件：三类典型问题情况' in contents
    assert '(联系人及电话：郭淼18801446826)' in contents
    assert not any('科技发展' in c or '互联网研究' in c for c in contents)
    assert [b['kind'] for b in blocks][3:] == ['seal', 'signature', 'seal', 'annex_note']


def test_right_side_short_line_after_annex_note_needs_blank_or_note_after():
    """附件说明后的右侧短行，若下面紧接的是不带圆括号的正文，不算落款。"""
    from backend.parsing.layout import classify_layout

    pages = [{'number': 1, 'width': 600, 'height': 2000, 'view_box': [0, 0, 600, 2000], 'ocr': True,
              'blocks': [{'id': f'p1:b{i}', 'page': 1, 'kind': 'text', 'text': text,
                          'boxes': [None] * len(text), 'confidence': .99, 'method': 'ocr',
                          'edge': False, 'bbox': [x, y, x2, y + 20]}
                         for i, (x, x2, y, text) in enumerate([
                             (80, 550, 300, '请认真贯彻落实。'),
                             (90, 330, 340, '附件：申请表'),
                             (380, 550, 380, '（右侧短注）'),
                             (80, 550, 420, '第四条材料由办公室归档。'),
                         ])]}]
    classify_layout(pages)
    assert all(b['kind'] == 'text' for b in pages[0]['blocks'])


def ocr_page(lines):
    """扫描首页：lines 为 (左, 右, 上, 下, 文字)，坐标按 600×2000 的页面。"""
    return {'number': 1, 'width': 600, 'height': 2000, 'view_box': [0, 0, 600, 2000], 'ocr': True,
            'blocks': [{'id': f'p1:b{i}', 'page': 1, 'kind': 'text', 'text': text,
                        'boxes': [None] * len(text), 'confidence': .99, 'method': 'ocr',
                        'edge': False, 'bbox': [x, y, x2, y2]}
                       for i, (x, x2, y, y2, text) in enumerate(lines)]}


def test_scanned_two_line_title_uses_line_height_and_centering():
    """扫描件没有字号：首页字高明显大于正文、左右居中的两行合成标题，第二行不并进正文（结余国拨资金通知）。"""
    from backend.parsing.layout import classify_layout

    pages = [ocr_page([
        (104, 486, 95, 129, '关于进一步优化国家科技计划项目结余'),
        (172, 419, 130, 162, '国拨资金使用管理的通知'),
        (76, 378, 180, 204, '各部门、各分院、北京工联科技有限公司：'),
        (106, 481, 207, 234, '为进一步规范和优化我院承担的国家科技计划项目结'),
        (76, 441, 236, 261, '题验收后结余国拨资金的使用和管理，现通知如下。'),
        (109, 208, 266, 287, '一、适用范围'),
        (108, 475, 293, 316, '本通知适用于所有由我院承担并已通过项目主管部门'),
        (76, 470, 322, 346, '或项目管理专业机构组织的结题验收的国家科技计划。'),
    ])]
    parsed = assemble_document(pages, classify_layout(pages))
    title, body = parsed['sections'][:2]
    assert title['kind'] == 'document_title'
    assert title['content'] == '关于进一步优化国家科技计划项目结余国拨资金使用管理的通知'
    assert body['content'].startswith('各部门')


def test_parenthesized_note_under_title_joins_title():
    """标题正下方居中、整行加圆括号的题注并入标题；标题下居中的“第一章”不并入（八项规定实施办法）。"""
    from backend.parsing.layout import classify_layout

    pages = [ocr_page([
        (106, 486, 94, 130, '中共中国工业互联网研究院委员会关于'),
        (105, 486, 129, 162, '贯彻落实中央八项规定精神的实施办法'),
        (246, 347, 171, 193, '(2023年修订)'),
        (107, 529, 219, 245, '为深入学习贯彻习近平新时代中国特色社会主义思想和党的'),
        (77, 409, 249, 272, '二十大精神，结合我院实际，制定本实施办法。'),
    ])]
    parsed = assemble_document(pages, classify_layout(pages))
    assert parsed['sections'][0]['content'].endswith('实施办法(2023年修订)')
    assert parsed['sections'][1]['content'].startswith('为深入学习')

    pages = [ocr_page([
        (106, 486, 94, 130, '中国工业互联网研究院档案管理办法'),
        (250, 350, 171, 193, '第一章 总则'),
        (77, 529, 219, 245, '第一条为规范档案管理，制定本办法。'),
    ])]
    parsed = assemble_document(pages, classify_layout(pages))
    assert parsed['sections'][0]['content'] == '中国工业互联网研究院档案管理办法'
    assert parsed['sections'][1]['content'] == '第一章 总则'


def test_annex_note_lists_following_items_aligned_under_first_number():
    """附件说明“附件：1.××”后逐行列出、序号与“1.”对齐的附件并入同一附件目录，不各成编号条目（信息发布平台管理办法）。"""
    from backend.parsing.pages import extract_pages

    raw = make_pdf_lines([(80, '附件：1.平台建设管理申请表'), (144, '2.后台管理员（宣传员）登记表'),
                          (144, '3.信息发布保密审核稿签（试行）'), (144, '4.平台关闭/撤销审批表'),
                          (144, '5.年审报告模板')])
    pages = extract_pages(raw)
    parsed = assemble_document(pages, '')
    assert [s['content'] for s in parsed['sections']] == [
        ('附件：1.平台建设管理申请表\n2.后台管理员（宣传员）登记表\n3.信息发布保密审核稿签（试行）'
         '\n4.平台关闭/撤销审批表\n5.年审报告模板')]


def make_pdf_lines(lines):
    """文字 PDF：每行 (左边距, 文字)，字号 16。"""
    from io import BytesIO

    from reportlab.lib.pagesizes import A4
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfgen import canvas

    if "STSong-Light" not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    stream = BytesIO()
    page = canvas.Canvas(stream, pagesize=A4)
    page.setFont("STSong-Light", 16)
    for row, (left, text) in enumerate(lines):
        page.drawString(left, A4[1] - 200 - row * 28, text)
    page.save()
    return stream.getvalue()
