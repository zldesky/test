"""
题目导入与试卷生成系统
- 支持导入 txt / csv / json / md / docx 文件自动识别题目
- 题库管理与组卷
- 在线答题与自动批改
"""
import re
import json
import sqlite3
import os
from datetime import datetime
from io import BytesIO

from flask import Flask, render_template, request, jsonify, g

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 32 * 1024 * 1024  # 32MB
app.config['UPLOAD_FOLDER'] = os.path.join(os.path.dirname(__file__), 'uploads')

DATABASE = os.path.join(os.path.dirname(__file__), 'question_bank.db')

# ─── 数据库工具 ───────────────────────────────────────────

def get_db():
    if 'db' not in g:
        g.db = sqlite3.connect(DATABASE)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA journal_mode=WAL")
        g.db.execute("PRAGMA foreign_keys=ON")
    return g.db


@app.teardown_appcontext
def close_db(exception):
    db = g.pop('db', None)
    if db is not None:
        db.close()


def init_db():
    db = sqlite3.connect(DATABASE)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS questions (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            qtype       TEXT    NOT NULL CHECK(qtype IN (
                            'single_choice','multi_choice','true_false','short_answer'
                        )),
            subject     TEXT    DEFAULT '',
            content     TEXT    NOT NULL,
            options     TEXT    DEFAULT '[]',   -- JSON array
            answer      TEXT    NOT NULL,       -- "A" / "A,B" / "对" / 任意文字
            explanation TEXT    DEFAULT '',
            tags        TEXT    DEFAULT '',
            source_file TEXT    DEFAULT '',
            created_at  TEXT    DEFAULT (datetime('now','localtime'))
        );

        CREATE TABLE IF NOT EXISTS exams (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            name         TEXT    NOT NULL,
            question_ids TEXT    NOT NULL,      -- JSON array of question ids
            created_at   TEXT    DEFAULT (datetime('now','localtime'))
        );

        CREATE TABLE IF NOT EXISTS exam_records (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            exam_id      INTEGER NOT NULL,
            exam_name    TEXT    NOT NULL,
            answers      TEXT    NOT NULL,      -- JSON: [{qid,user_answer}]
            score        REAL,
            total        INTEGER,
            detail       TEXT,                  -- JSON: per-question result
            created_at   TEXT    DEFAULT (datetime('now','localtime')),
            FOREIGN KEY (exam_id) REFERENCES exams(id) ON DELETE CASCADE
        );
    """)
    db.commit()
    db.close()


# ─── 题目解析引擎 ─────────────────────────────────────────

# ─── 题目块分割 ───────────────────────────────────────────

# 匹配题号行开头: "1." / "2)" / "3、" / "（1）" 等
QUESTION_NUMBER_RE = re.compile(
    r'^\s*(?:\d+[\.\)、]\s*|[(（]\s*\d+\s*[)）]\s*)', re.MULTILINE
)

# 匹配选项行: "A." / "B)" / "C、" 等
OPTION_LINE_RE = re.compile(r'^\s*([A-E])[\.\)、]\s*(.+)$')

# 判断题答案匹配
TF_ANSWER_RE = re.compile(
    r'[（(]\s*(对|错|正确|错误|是|否|对\s*/\s*错|是\s*/\s*否|正确\s*/\s*错误|'
    r'[✓✗✔✘✅❌]|[Tt]rue|[Ff]alse|true\s*/\s*false|'
    r'Y|N|yes|no|y\s*/\s*n|yes\s*/\s*no|√|×|√\s*/\s*×)\s*[)）]?\s*$'
)

# 多选关键词
MULTI_SELECT_KW = re.compile(r'(多选|不定项|多选题|多项选择|不定向)', re.IGNORECASE)

# 问答标记（题干以问号、冒号、"简述"、"请"等结尾且无选项）
SHORT_ANSWER_MARKER = re.compile(r'[?？。：:]\s*$|^(请|简述|简答|说明|列举|比较|分析)')

# 题型标签: 【单选题】【多选题】【判断题】【简答题】等
TYPE_TAG_RE = re.compile(r'[【\[]\s*(单选题|多选题|判断题|简答题|问答题|单选|多选|判断|简答|问答)\s*[】\]]')

# 题型标签到内部qtype的映射
TYPE_TAG_MAP = {
    '单选题': 'single_choice', '单选': 'single_choice',
    '多选题': 'multi_choice', '多选': 'multi_choice',
    '判断题': 'true_false', '判断': 'true_false',
    '简答题': 'short_answer', '问答题': 'short_answer',
    '简答': 'short_answer', '问答': 'short_answer',
}

# 答案行: "答案：B" / "答案: A,C" / "答案：对"
ANSWER_LINE_RE = re.compile(r'^\s*答案\s*[：:]\s*(.+?)\s*$')


def _split_question_blocks(text: str) -> list[tuple[int, str]]:
    """将文本按题号切分成题目块，返回 (起始位置, 块文本) 列表"""
    blocks = []
    for m in QUESTION_NUMBER_RE.finditer(text):
        start = m.start()
        blocks.append(start)
    if not blocks:
        return []

    result = []
    for i, pos in enumerate(blocks):
        end = blocks[i + 1] if i + 1 < len(blocks) else len(text)
        block_text = text[pos:end].strip()
        result.append((pos, block_text))
    return result


def _parse_options(lines: list[str]) -> list[str]:
    """从行列表中提取选项文本"""
    options = []
    for line in lines:
        m = OPTION_LINE_RE.match(line)
        if m:
            options.append(m.group(2).strip())
    return options


def _classify_choice(content: str) -> str:
    """根据题干内容判断是单选题还是多选题"""
    if MULTI_SELECT_KW.search(content):
        return 'multi_choice'
    return 'single_choice'


TF_MAP = {'对': '对', '错': '错', '正确': '对', '错误': '错', '是': '对', '否': '错',
          'true': '对', 'false': '错', 'yes': '对', 'no': '错', 't': '对', 'f': '错',
          'y': '对', 'n': '错', '√': '对', '×': '错', '✓': '对', '✗': '错',
          '✔': '对', '✘': '错', '✅': '对', '❌': '错'}
PLACEHOLDER_RE = re.compile(r'[/／]')


def parse_txt(text: str) -> list[dict]:
    """解析纯文本 — 分块后逐块识别题型"""
    questions = []
    blocks = _split_question_blocks(text)

    for pos, block in blocks:
        lines = block.split('\n')
        if not lines:
            continue

        # 第一行是题干
        first_line = lines[0].strip()
        # 去掉题号前缀
        content = QUESTION_NUMBER_RE.sub('', first_line, count=1).strip()
        rest_lines = [l.strip() for l in lines[1:] if l.strip()]

        # ── 从题干提取题型标签并剥离 ──
        tag_qtype = None
        tag_match = TYPE_TAG_RE.search(content)
        if tag_match:
            tag_qtype = TYPE_TAG_MAP.get(tag_match.group(1))
            content = TYPE_TAG_RE.sub('', content).strip()

        # ── 从剩余行提取答案行 ──
        answer = ''
        non_answer_lines = []
        for line in rest_lines:
            ans_m = ANSWER_LINE_RE.match(line)
            if ans_m:
                answer = ans_m.group(1).strip()
            else:
                non_answer_lines.append(line)
        rest_lines = non_answer_lines

        # 解析选项
        options = _parse_options(rest_lines)

        # ── 有题型标签 → 按标签分类 ──
        if tag_qtype == 'true_false':
            questions.append({
                'qtype': 'true_false',
                'content': content,
                'options': json.dumps(['对', '错'], ensure_ascii=False),
                'answer': answer,
            })
            continue

        if tag_qtype == 'short_answer':
            questions.append({
                'qtype': 'short_answer',
                'content': content,
                'options': '[]',
                'answer': answer,
            })
            continue

        if tag_qtype in ('single_choice', 'multi_choice'):
            questions.append({
                'qtype': tag_qtype,
                'content': content,
                'options': json.dumps(options, ensure_ascii=False),
                'answer': answer,
            })
            continue

        # ── 无标签 → 自动检测（兼容旧格式）──

        # 检测判断题（内联答案在题干中）
        tf_match = TF_ANSWER_RE.search(first_line)
        if tf_match:
            raw_ans = tf_match.group(1).strip()
            content = TF_ANSWER_RE.sub('', first_line).strip()
            content = QUESTION_NUMBER_RE.sub('', content, count=1).strip()
            if PLACEHOLDER_RE.search(raw_ans):
                answer = ''
            else:
                answer = TF_MAP.get(raw_ans.lower(), raw_ans)
            questions.append({
                'qtype': 'true_false',
                'content': content,
                'options': json.dumps(['对', '错'], ensure_ascii=False),
                'answer': answer,
            })
            continue

        # 检测选择题（有 A/B/C 选项行）
        if len(options) >= 2:
            qtype = _classify_choice(content)
            questions.append({
                'qtype': qtype,
                'content': content,
                'options': json.dumps(options, ensure_ascii=False),
                'answer': answer,
            })
            continue

        # 检测问答题（无选项行但有问答特征）
        if SHORT_ANSWER_MARKER.search(content):
            questions.append({
                'qtype': 'short_answer',
                'content': content,
                'options': '[]',
                'answer': answer,
            })
            continue

        # ── 兜底：有内容就当问答题 ──
        if content:
            questions.append({
                'qtype': 'short_answer',
                'content': content,
                'options': '[]',
                'answer': answer,
            })

    return questions


def parse_csv(text: str) -> list[dict]:
    """解析 CSV（可带表头或纯数据行）"""
    import csv, io
    reader = csv.reader(io.StringIO(text))
    rows = [row for row in reader if row and any(c.strip() for c in row)]
    if not rows:
        return []

    # 判断是否有表头
    header = rows[0]
    has_header = any(
        h.strip().lower() in ('题型', '题目', '题干', '选项a', '选项b', '答案', 'qtype', 'content', 'answer', 'type')
        for h in header
    )
    data_rows = rows[1:] if has_header else rows
    questions = []

    for row in data_rows:
        if len(row) < 2:
            continue
        # 多列模式
        if len(row) >= 4 and has_header:
            qtype_map = {
                '单选题': 'single_choice', '单选': 'single_choice',
                '多选题': 'multi_choice', '多选': 'multi_choice',
                '判断题': 'true_false', '判断': 'true_false',
                '问答题': 'short_answer', '问答': 'short_answer', '简答': 'short_answer',
                'single': 'single_choice', 'multiple': 'multi_choice',
                'truefalse': 'true_false', 'short': 'short_answer',
            }
            raw_type = row[0].strip() if row[0].strip() else 'single_choice'
            qtype = qtype_map.get(raw_type, 'single_choice')
            content = row[1].strip() if len(row) > 1 else ''
            opts = row[2:6] if len(row) > 2 else []
            opts = [o.strip() for o in opts if o.strip()]
            answer = row[6].strip() if len(row) > 6 else ''
            explanation = row[7].strip() if len(row) > 7 else ''
            questions.append({
                'qtype': qtype,
                'content': content,
                'options': json.dumps(opts, ensure_ascii=False),
                'answer': answer,
                'explanation': explanation,
            })
        else:
            # 简单模式：按内容格式智能识别
            text_block = '\n'.join(row)
            questions.extend(parse_txt(text_block))

    return questions


def parse_json_file(text: str) -> list[dict]:
    """解析 JSON 格式的题目"""
    data = json.loads(text)
    if isinstance(data, dict):
        data = data.get('questions', data.get('data', [data]))
    if not isinstance(data, list):
        return []

    questions = []
    for item in data:
        qtype = item.get('type', item.get('qtype', 'single_choice'))
        content = item.get('content', item.get('question', item.get('题干', '')))
        opts = item.get('options', item.get('choices', item.get('选项', [])))
        answer = item.get('answer', item.get('答案', ''))
        explanation = item.get('explanation', item.get('解析', ''))
        tags = item.get('tags', item.get('标签', ''))

        questions.append({
            'qtype': qtype if qtype in ('single_choice','multi_choice','true_false','short_answer') else 'single_choice',
            'content': str(content).strip(),
            'options': json.dumps(opts, ensure_ascii=False) if isinstance(opts, list) else str(opts),
            'answer': str(answer).strip(),
            'explanation': str(explanation).strip(),
            'tags': str(tags).strip(),
        })
    return questions


def parse_markdown(text: str) -> list[dict]:
    """解析 Markdown 中的题目（常见格式）"""
    # 去除代码块标记但保留内容
    text = re.sub(r'```\w*\n?', '', text)
    return parse_txt(text)


def detect_and_parse(filename: str, content: bytes) -> list[dict]:
    """根据文件扩展名和内容自动识别并解析题目"""
    ext = os.path.splitext(filename)[1].lower()
    questions = []

    if ext in ('.txt', ''):
        text = _decode_content(content)
        questions = parse_txt(text)

    elif ext == '.csv':
        text = _decode_content(content)
        questions = parse_csv(text)

    elif ext == '.json':
        text = _decode_content(content)
        questions = parse_json_file(text)

    elif ext in ('.md', '.markdown'):
        text = _decode_content(content)
        questions = parse_markdown(text)

    elif ext == '.docx':
        try:
            from docx import Document
            doc = Document(BytesIO(content))
            text = '\n'.join(p.text for p in doc.paragraphs)
            questions = parse_txt(text)
        except ImportError:
            raise RuntimeError('python-docx 未安装，无法解析 docx 文件')

    elif ext in ('.xlsx', '.xls'):
        try:
            import openpyxl
            wb = openpyxl.load_workbook(BytesIO(content), read_only=True)
            ws = wb.active
            rows = [[str(c.value or '') for c in row] for row in ws.iter_rows()]
            # 转成 CSV 格式文本
            import csv, io
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerows(rows)
            questions = parse_csv(buf.getvalue())
            wb.close()
        except ImportError:
            raise RuntimeError('openpyxl 未安装，无法解析 Excel 文件')

    else:
        # 尝试作为纯文本解析
        text = _decode_content(content)
        questions = parse_txt(text)

    return questions


def _decode_content(content: bytes) -> str:
    """尝试多种编码解码文本"""
    for enc in ('utf-8', 'gbk', 'gb2312', 'gb18030', 'latin-1'):
        try:
            return content.decode(enc)
        except (UnicodeDecodeError, UnicodeError):
            continue
    return content.decode('utf-8', errors='replace')


# ─── API 路由 ─────────────────────────────────────────────

@app.route('/')
def index():
    return render_template('index.html')


# ─── 题目 CRUD ────────────────────────────────────────────

@app.route('/api/questions', methods=['GET'])
def api_questions_list():
    """获取题目列表，支持搜索和筛选"""
    db = get_db()
    qtype = request.args.get('qtype', '')
    keyword = request.args.get('keyword', '')
    page = int(request.args.get('page', 1))
    per_page = int(request.args.get('per_page', 50))

    conditions = []
    params = []
    if qtype:
        conditions.append('qtype = ?')
        params.append(qtype)
    if keyword:
        conditions.append('(content LIKE ? OR tags LIKE ? OR explanation LIKE ?)')
        kw = f'%{keyword}%'
        params.extend([kw, kw, kw])

    where = ('WHERE ' + ' AND '.join(conditions)) if conditions else ''
    count_sql = f'SELECT COUNT(*) FROM questions {where}'
    total = db.execute(count_sql, params).fetchone()[0]

    offset = (page - 1) * per_page
    sql = f'SELECT * FROM questions {where} ORDER BY id DESC LIMIT ? OFFSET ?'
    rows = db.execute(sql, params + [per_page, offset]).fetchall()

    questions = []
    for r in rows:
        q = dict(r)
        q['options'] = json.loads(q.get('options', '[]'))
        questions.append(q)

    return jsonify({
        'questions': questions,
        'total': total,
        'page': page,
        'per_page': per_page,
        'total_pages': (total + per_page - 1) // per_page
    })


@app.route('/api/questions/<int:qid>', methods=['GET'])
def api_question_detail(qid):
    db = get_db()
    r = db.execute('SELECT * FROM questions WHERE id=?', [qid]).fetchone()
    if not r:
        return jsonify({'error': '题目不存在'}), 404
    q = dict(r)
    q['options'] = json.loads(q.get('options', '[]'))
    return jsonify(q)


@app.route('/api/questions/<int:qid>', methods=['PUT'])
def api_question_update(qid):
    db = get_db()
    data = request.get_json()
    if not data:
        return jsonify({'error': '无效数据'}), 400

    allowed = ['qtype', 'subject', 'content', 'options', 'answer', 'explanation', 'tags']
    updates = {k: data[k] for k in allowed if k in data}
    if not updates:
        return jsonify({'error': '无有效字段'}), 400

    if 'options' in updates and isinstance(updates['options'], list):
        updates['options'] = json.dumps(updates['options'], ensure_ascii=False)

    set_clause = ', '.join(f'{k}=?' for k in updates)
    values = list(updates.values()) + [qid]
    db.execute(f'UPDATE questions SET {set_clause} WHERE id=?', values)
    db.commit()
    return jsonify({'success': True})


@app.route('/api/questions/<int:qid>', methods=['DELETE'])
def api_question_delete(qid):
    db = get_db()
    db.execute('DELETE FROM questions WHERE id=?', [qid])
    db.commit()
    return jsonify({'success': True})


@app.route('/api/questions/batch-delete', methods=['POST'])
def api_questions_batch_delete():
    data = request.get_json()
    ids = data.get('ids', [])
    if not ids:
        return jsonify({'error': '未指定题目ID'}), 400
    db = get_db()
    db.execute(f"DELETE FROM questions WHERE id IN ({','.join('?'*len(ids))})", ids)
    db.commit()
    return jsonify({'success': True, 'deleted': len(ids)})


# ─── 文件导入 ─────────────────────────────────────────────

@app.route('/api/import', methods=['POST'])
def api_import_file():
    """导入文件并自动识别题目"""
    if 'file' not in request.files:
        return jsonify({'error': '未上传文件'}), 400

    file = request.files['file']
    if file.filename == '':
        return jsonify({'error': '文件名为空'}), 400

    content = file.read()
    if not content:
        return jsonify({'error': '文件内容为空'}), 400

    try:
        questions = detect_and_parse(file.filename, content)
    except RuntimeError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        return jsonify({'error': f'解析失败: {str(e)}'}), 400

    if not questions:
        return jsonify({'questions': [], 'message': '未能识别出题目，请检查文件格式'})

    return jsonify({
        'questions': questions,
        'total_found': len(questions),
        'filename': file.filename,
    })


@app.route('/api/import/confirm', methods=['POST'])
def api_import_confirm():
    """确认导入解析出的题目到题库"""
    data = request.get_json()
    questions = data.get('questions', [])
    if not questions:
        return jsonify({'error': '无题目可导入'}), 400

    db = get_db()
    imported = 0
    for q in questions:
        opts = q.get('options', '[]')
        if isinstance(opts, list):
            opts = json.dumps(opts, ensure_ascii=False)
        db.execute("""INSERT INTO questions (qtype, subject, content, options, answer, explanation, tags, source_file)
                      VALUES (?,?,?,?,?,?,?,?)""",
                   [q.get('qtype', 'single_choice'),
                    q.get('subject', ''),
                    q.get('content', ''),
                    opts,
                    q.get('answer', ''),
                    q.get('explanation', ''),
                    q.get('tags', ''),
                    q.get('source_file', '')])
        imported += 1
    db.commit()
    return jsonify({'success': True, 'imported': imported})


# ─── 试卷 ─────────────────────────────────────────────────

@app.route('/api/exams', methods=['GET'])
def api_exams_list():
    db = get_db()
    rows = db.execute('SELECT * FROM exams ORDER BY id DESC').fetchall()
    exams = []
    for r in rows:
        e = dict(r)
        ids = json.loads(e['question_ids'])
        e['question_count'] = len(ids)
        exams.append(e)
    return jsonify(exams)


@app.route('/api/exams', methods=['POST'])
def api_exam_create():
    """创建试卷"""
    data = request.get_json()
    name = data.get('name', '').strip()
    question_ids = data.get('question_ids', [])
    if not name:
        return jsonify({'error': '试卷名称不能为空'}), 400
    if not question_ids:
        return jsonify({'error': '请至少选择一道题目'}), 400

    db = get_db()
    db.execute('INSERT INTO exams (name, question_ids) VALUES (?,?)',
               [name, json.dumps(question_ids)])
    db.commit()
    return jsonify({'success': True, 'id': db.execute('SELECT last_insert_rowid()').fetchone()[0]})


@app.route('/api/exams/<int:eid>', methods=['DELETE'])
def api_exam_delete(eid):
    db = get_db()
    db.execute('DELETE FROM exams WHERE id=?', [eid])
    db.execute('DELETE FROM exam_records WHERE exam_id=?', [eid])
    db.commit()
    return jsonify({'success': True})


@app.route('/api/exams/<int:eid>/questions', methods=['GET'])
def api_exam_questions(eid):
    """获取试卷的所有题目（含答案与否根据参数）"""
    db = get_db()
    exam = db.execute('SELECT * FROM exams WHERE id=?', [eid]).fetchone()
    if not exam:
        return jsonify({'error': '试卷不存在'}), 404

    try:
        ids = json.loads(exam['question_ids'])
    except (json.JSONDecodeError, TypeError):
        return jsonify({'error': '试卷数据格式错误'}), 500
    
    if not ids or not isinstance(ids, list):
        return jsonify({'exam': dict(exam), 'questions': [], 'total': 0})
    
    with_answers = request.args.get('answers', '0') == '1'

    questions = []
    for qid in ids:
        r = db.execute('SELECT * FROM questions WHERE id=?', [qid]).fetchone()
        if r:
            q = dict(r)
            try:
                q['options'] = json.loads(q.get('options', '[]'))
            except (json.JSONDecodeError, TypeError):
                q['options'] = []
            if not with_answers:
                del q['answer']
                del q['explanation']
            questions.append(q)

    return jsonify({
        'exam': dict(exam),
        'questions': questions,
        'total': len(questions),
    })


# ─── 答题与评分 ───────────────────────────────────────────

@app.route('/api/exams/<int:eid>/submit', methods=['POST'])
def api_exam_submit(eid):
    """提交试卷并评分"""
    db = get_db()
    exam = db.execute('SELECT * FROM exams WHERE id=?', [eid]).fetchone()
    if not exam:
        return jsonify({'error': '试卷不存在'}), 404

    data = request.get_json()
    user_answers = data.get('answers', {})  # {qid: user_answer}

    ids = json.loads(exam['question_ids'])
    total = len(ids)
    correct = 0
    detail = []

    for qid in ids:
        r = db.execute('SELECT * FROM questions WHERE id=?', [qid]).fetchone()
        if not r:
            continue
        q = dict(r)
        q['options'] = json.loads(q.get('options', '[]'))

        user_ans = str(user_answers.get(str(qid), '')).strip()
        correct_ans = q['answer'].strip()

        is_correct = False
        if q['qtype'] in ('single_choice', 'true_false'):
            is_correct = user_ans.upper() == correct_ans.upper()
        elif q['qtype'] == 'multi_choice':
            # 多选：比较答案集合（排序后比较）
            u_set = set(re.split(r'[,，\s]+', user_ans.upper())) - {''}
            c_set = set(re.split(r'[,，\s]+', correct_ans.upper())) - {''}
            is_correct = u_set == c_set
        elif q['qtype'] == 'short_answer':
            # 简答：关键词匹配 + 宽松比较
            is_correct = _check_short_answer(user_ans, correct_ans)

        if is_correct:
            correct += 1

        detail.append({
            'qid': q['id'],
            'qtype': q['qtype'],
            'content': q['content'],
            'options': q['options'],
            'correct_answer': q['answer'],
            'user_answer': user_ans,
            'is_correct': is_correct,
            'explanation': q.get('explanation', ''),
        })

    score = round(correct / total * 100, 1) if total > 0 else 0

    # 保存答题记录
    db.execute("""INSERT INTO exam_records (exam_id, exam_name, answers, score, total, detail)
                  VALUES (?,?,?,?,?,?)""",
               [eid, exam['name'],
                json.dumps(user_answers, ensure_ascii=False),
                score, total,
                json.dumps(detail, ensure_ascii=False)])
    db.commit()

    return jsonify({
        'score': score,
        'correct': correct,
        'total': total,
        'detail': detail,
    })


def _check_short_answer(user_ans: str, correct_ans: str) -> bool:
    """简答评分：关键词交集匹配"""
    if not user_ans and not correct_ans:
        return True
    if not user_ans or not correct_ans:
        return False
    ua = user_ans.strip().lower()
    ca = correct_ans.strip().lower()
    # 完全匹配
    if ua == ca:
        return True
    # 关键词匹配（答案中含分号认为是关键词列表）
    if '；' in ca or ';' in ca:
        keywords = [k.strip().lower() for k in re.split(r'[；;]', ca) if k.strip()]
        matched = sum(1 for k in keywords if k in ua)
        return matched >= len(keywords) * 0.5  # 匹配半数以上关键词算对
    # 短答案：一方包含另一方
    if len(ca) < 20:
        return ua in ca or ca in ua
    return False


# ─── 答题记录 ─────────────────────────────────────────────

@app.route('/api/exams/<int:eid>/records', methods=['GET'])
def api_exam_records(eid):
    db = get_db()
    rows = db.execute(
        'SELECT * FROM exam_records WHERE exam_id=? ORDER BY id DESC', [eid]
    ).fetchall()
    records = []
    for r in rows:
        rec = dict(r)
        rec['detail'] = json.loads(rec.get('detail', '[]'))
        records.append(rec)
    return jsonify(records)


@app.route('/api/records', methods=['GET'])
def api_all_records():
    db = get_db()
    rows = db.execute(
        'SELECT * FROM exam_records ORDER BY id DESC LIMIT 100'
    ).fetchall()
    records = []
    for r in rows:
        rec = dict(r)
        rec['detail'] = json.loads(rec.get('detail', '[]'))
        records.append(rec)
    return jsonify(records)


@app.route('/api/stats', methods=['GET'])
def api_stats():
    """统计信息"""
    db = get_db()
    total_q = db.execute('SELECT COUNT(*) FROM questions').fetchone()[0]
    qtype_counts = {}
    for r in db.execute('SELECT qtype, COUNT(*) as cnt FROM questions GROUP BY qtype').fetchall():
        qtype_counts[r['qtype']] = r['cnt']
    total_exams = db.execute('SELECT COUNT(*) FROM exams').fetchone()[0]
    total_records = db.execute('SELECT COUNT(*) FROM exam_records').fetchone()[0]
    avg_score = db.execute('SELECT AVG(score) FROM exam_records').fetchone()[0]
    return jsonify({
        'total_questions': total_q,
        'qtype_counts': qtype_counts,
        'total_exams': total_exams,
        'total_records': total_records,
        'avg_score': round(avg_score, 1) if avg_score else 0,
    })


# ─── 启动 ─────────────────────────────────────────────────

if __name__ == '__main__':
    os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
    init_db()
    
    # 支持云端部署：从环境变量获取端口，默认为 5000
    port = int(os.environ.get('PORT', 5000))
    host = os.environ.get('HOST', '0.0.0.0')
    
    print('=' * 55)
    print('  题目导入与试卷生成系统')
    print(f'  地址: http://{host}:{port}')
    print('=' * 55)
    app.run(debug=False, host=host, port=port)
