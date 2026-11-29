"""Project transport evidence into sender-facing receipts without advancing the mail state."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3


def matches(item_json, mail):
    try:
        item = json.loads(item_json)
        parts = item['content']
        if item['type'] != 'userMessage' or len(parts) != 1 or parts[0]['type'] != 'text':
            return False
        text = parts[0]['text']
        if mail['reply_mode'] == 'none':
            expected = f"Claude〔{mail['id']}〕\n{mail['body']}"
            # Desktop may append a line ending when it imports a queued user message.
            if text in (expected, expected+'\n', expected+'\r\n'):
                return True
        header, _, rest = text.partition('\n')
        if header != 'Claude 来信' and not header.startswith('CloudCLI 配对来信。'):
            return False
        packet = json.loads(rest.split('\n', 1)[0])
        return packet == dict(kind='message', id=mail['id'], reply_to=None, reply_mode=mail['reply_mode'],
                              text=mail['body'], **{'from':mail['cc'], 'to':mail['desktop']})
    except (ValueError, KeyError, IndexError, TypeError):
        return False


def enrich(store, history_path, rows, only_id=None):
    with closing(store._connect()) as db:
        reviews=db.execute("""SELECT r.request_id,r.conclusion_id,r.closed_reason,d.request_id IS NOT NULL
            FROM review_requests r LEFT JOIN review_reports d ON d.request_id=r.request_id
            WHERE ? IS NULL OR r.request_id=? OR r.conclusion_id=?""",
                           (only_id,only_id,only_id)).fetchall()
        evidence_by_request={}
        for key,kind,name in db.execute("""SELECT r.request_id,m.kind,m.name FROM review_requests r
                JOIN review_materials m ON m.request_id=r.request_id
                WHERE ? IS NULL OR r.request_id=? OR r.conclusion_id=? ORDER BY m.rowid""",(only_id,only_id,only_id)):
            evidence_by_request.setdefault(key,[]).append(dict(kind=kind,name=name))
        inquiries=db.execute("""SELECT request_id,review_id,result_id,closed_reason FROM evidence_requests
            WHERE ? IS NULL OR ? IN (request_id,review_id,result_id) ORDER BY rowid""",(only_id,only_id)).fetchall()
        if only_id:
            selected={only_id,*(r[0] for r in reviews),*(r[1] for r in reviews)}
            selected.update(key for inquiry in inquiries for key in inquiry[:3])
            rows=[m for m in rows if m['id'] in selected]
        saved = dict(db.execute('SELECT mail_id,turn_id FROM delivery_evidence'))
        has_inbox = db.execute("SELECT 1 FROM sqlite_master WHERE name='paired_letters'").fetchone()
        claims = dict(db.execute("""SELECT l.mail_id,l.target_turn FROM paired_letters l
            JOIN mail m ON m.id=l.mail_id WHERE l.taken_at IS NOT NULL
            AND coalesce(m.detail,'') NOT LIKE '监听输出待核对；%'""")) if has_inbox else {}
        missing = [m for m in rows if m['source']=='cc' and m['id'] not in saved and m['id'] not in claims
                   and m['state'] not in ('queued','failed','cancelled') and m['detail']!='配对收件箱待领取']
        discovered = []
        if missing and Path(history_path).is_file():
            try:
                with closing(sqlite3.connect(Path(history_path).resolve().as_uri()+'?mode=ro',uri=True,timeout=.25)) as native:
                    for m in missing:
                        candidates = native.execute("""SELECT turn_id,item_json FROM thread_items
                            WHERE thread_id=? AND item_type='userMessage' AND instr(item_json,?)>0""",
                            (m['desktop'],m['id']))
                        turn = next((turn for turn,item in candidates if matches(item,m)), None)
                        if turn:
                            saved[m['id']] = turn
                            discovered.append((m['id'],turn))
            except sqlite3.OperationalError:
                pass  # An unavailable history provides no new evidence.
        if discovered:
            with db:
                db.executemany('INSERT OR IGNORE INTO delivery_evidence(mail_id,turn_id) VALUES(?,?)',discovered)
        for m in rows:
            detail, state = m['detail'] or '', m['state']
            stage, evidence = 'registered','桥已登记信件'
            if m['id'] in saved:
                stage,evidence='delivered','Desktop 原生用户消息已核对信件 ID 和完整正文 · 回合 '+saved[m['id']]
            elif m['id'] in claims:
                stage,evidence='delivered','同回合首次领取 · '+claims[m['id']]
            elif (m['source']=='desktop' and (detail.startswith('CC 单向消息回合已完成') or
                  state=='awaiting_reply' or m['reply'] is not None)):
                stage,evidence='delivered','Claude 回合完成或已返回答复'
            elif m['source']=='cc' and (m['reply'] is not None or detail.startswith(('Desktop 工具结束后取件','MCP 领取；'))):
                stage,evidence='delivered','目标已领取或已对原信答复'
            elif m['source']=='cc' and detail.startswith('Desktop 原生队列已接收'):
                stage,evidence='native_queued','Desktop 原生队列已有提交回执'
            elif state in ('failed','cancelled') or (state=='unknown' and detail!='配对收件箱待领取'):
                stage,evidence=state,detail
            elif state in ('submitting','returning'):
                evidence='正在投递，等待回执'
            elif detail=='配对收件箱待领取':
                evidence='已进入同回合收件箱，等候领取'
            m.update(receipt=stage,receipt_evidence=evidence)
        feedback = db.execute("""SELECT f.*,b.cc,b.desktop,b.cc_title,b.desktop_title FROM send_feedback f
            JOIN bindings b ON b.id=f.binding_id WHERE f.id NOT LIKE 'delivery:%'
            AND (? IS NULL OR f.id=?) ORDER BY f.rowid""",(only_id,only_id))
        for f in feedback:
            resolved=(f['result'] or '').startswith(('修正后已登记','原信已关闭或已有答复'))
            rows.append(dict(id=f['id'],binding_id=f['binding_id'],source=f['sender'],state='resolved' if resolved else 'not_sent',
                             receipt='not_sent',receipt_evidence=f['reason'],body='发信失败 · '+f['reason'],
                             detail=f['result'] or {'queued':'等待提醒发件方','sending':'正在提醒发件方',
                             'shown':'已提示发件方','unknown':'提醒结果待核对'}.get(f['state'],f['state']),
                             reply=None,reply_mode='none',created=f['created'],cc=f['cc'],desktop=f['desktop'],
                             cc_title=f['cc_title'],desktop_title=f['desktop_title']))
        by_id={r['id']:r for r in rows}
        awaiting={parent for _,parent,answer,reason in inquiries if parent and not reason
                  and by_id.get(answer,{}).get('receipt')!='delivered'}
        for key,result,closed,archived in reviews:
            request=by_id.get(key)
            if not request:
                continue
            if closed:
                label='评审已关闭 · '+closed
                action='需要再次评审时另行发起。'
            elif result:
                # The worker may link a new conclusion after messages() took
                # its snapshot. A later refresh can acquire its receipt.
                reply=by_id.get(result)
                stage=reply['receipt'] if reply else 'registered'
                label={'delivered':'评审结论已送达发起方','native_queued':'结论已入原生队列，待发起方读取',
                       'registered':'结论已登记，待送达'}.get(stage,'结论投递待核对 · '+stage)
                label+=' · '+result
                action='在发起方聊天核对结论。' if stage=='delivered' else '用结论编号核对其投递进度。'
            elif key in awaiting:
                label='评审待证据'
                action='等候原索证返回；按索证编号查询进展。'
            elif request['state']=='notified' and request['source']=='desktop':
                label='评审回合已结束，待回传结论'
                action='在原评审会话用 send 的 review_to 和此原信编号补交可共享的结论。'
            elif request['state'] in ('failed','unknown','cancelled'):
                label='评审原信需核对 · '+request['state']
                action='按原信编号核对原生会话和工作台记录。'
            else:
                label='评审委托待结论'
                action='可继续独立工作，等待评审结论。'
            request.update(review_status=label,conclusion_id=result,next_action=action)
            request['receipt_evidence']+=' · '+label
            materials=evidence_by_request.get(key,[])
            for item in (request,by_id.get(result)):
                if item is None:
                    continue
                item.update(review_materials=materials,full_text_available=bool(archived))
                if materials:
                    item['receipt_evidence']+='\n本回合材料：'+'；'.join(m['kind']+' · '+m['name'] for m in materials)
                elif archived:
                    item['receipt_evidence']+='\n本回合无可核对的图像或播放器工具回执。'
        for request,parent,result,closed in inquiries:
            stage=by_id.get(result,{}).get('receipt','registered') if result else None
            request_stage=by_id.get(request,{}).get('receipt')
            if closed:
                status='已关闭 · '+closed
            elif result:
                status='证据已送达原会话' if stage=='delivered' else '返回投递状态 · '+stage
            elif request_stage in ('unknown','failed','cancelled'):
                status='请求需核对 · '+request_stage
            else:
                status='待 Astra 返回证据'
            for key in (request,result):
                if key in by_id:
                    by_id[key].update(evidence_request_id=request,evidence_review_id=parent,
                                      evidence_result_id=result,evidence_status=status)
                    by_id[key]['receipt_evidence']+=' · '+status
            if parent in by_id:
                by_id[parent].setdefault('evidence_requests',[]).append(dict(request=request,result=result,status=status))
        if only_id:
            rows=[r for r in rows if r['id']==only_id]
    for row in rows:
        row.setdefault('next_action',receipt_action(row))
    return sorted(rows,key=lambda m:m['created'])


def receipt_action(row):
    stage = row['receipt']
    if stage == 'not_sent':
        if row['state'] == 'resolved':
            return '查看处理详情中的修正结果。'
        return '按错误编号查看原因和修正进度；确认仍未登记后再修正发件。'
    if stage == 'delivered':
        return '在收件会话中核对任务结果。'
    if stage == 'native_queued':
        return '等待 Desktop 处理，稍后用原编号查询。'
    if stage == 'unknown' or row['state'] in ('submitting', 'submitted', 'returning'):
        return '用原编号核对接收方会话，再决定如何处理；请勿重复投递。'
    if stage == 'failed':
        return '先核对双方会话及失败详情；确认原信未送达后再处理。'
    if stage == 'cancelled':
        return '该记录已关闭，可在处理详情查看原因。'
    return '保留当前编号，稍后查询投递进度。'
