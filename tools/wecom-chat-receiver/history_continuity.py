"""Evidence for a tall rich row continuing across two adjacent short drags.

Not a global one-message dedup rule: it only carries metadata already read in
full, under a measured forward displacement smaller than that same bubble.
"""
from receiver import ReceiveError, message_key, merge_older,forwarded_title_only_variant


def rendered_forward_title(a,b):
    return forwarded_title_only_variant(a,b)


def carry_forwarded_titles(page,body,previous):
    """Resolve a delayed card heading only with a second measured row.

    Matching previews alone never align occurrences. The two rows must move
    together by the bounded distance of this one older-page gesture.
    """
    rows=body.get('_history_rows',[])
    for row in rows:
        row['message']=page[row['index']]
    if not previous:return
    old_rows=previous.get('_history_rows',[])
    fraction=previous.get('_safe_older_fraction',.044 if previous.get('_narrow_older') else .08)
    bound=2*fraction*previous['size'][1]*1.4+.01
    def content_top(row):
        box=row.get('motion_box',row['box'])
        return box['pos'][1]-box['size'][1]/2
    for row in rows:
        matches=[]
        raw_message=dict(row['message'])
        for old in old_rows:
            if 'message' not in old:continue
            if (content_top(old)<=previous['pos'][1]-previous['size'][1]/2+.002
                    or content_top(row)<=body['pos'][1]-body['size'][1]/2+.002):continue
            delta=content_top(row)-content_top(old)
            if not .001<delta<=bound:continue
            # After a two-row proof, the unchanged preview can keep that
            # physical card tracked when its following neighbor is clipped.
            # The commanded travel must remain well below the full row's
            # height, and neither page may contain a second matching card.
            family={message_key(old['message']),message_key(old.get('rendered_message',old['message']))}
            full_height=old.get('title_full_height',old['box']['size'][1])
            old_motion=old.get('motion_box',old['box']);motion=row.get('motion_box',row['box'])
            if (old.get('title_motion_verified') and message_key(raw_message)in family
                    and full_height>=bound*2
                    and abs(old_motion['pos'][0]-motion['pos'][0])<.001
                    and abs(old_motion['size'][0]-motion['size'][0])<.001
                    and sum(message_key(r['message'])in family for r in rows)==1
                    and sum(message_key(r['message'])in family for r in old_rows)==1):
                matches.append(old)
                continue
            unchanged_forward=(message_key(old['message'])==message_key(raw_message)
                and raw_message.get('type')=='attachment'and raw_message.get('attachment_kind')=='card'
                and len(raw_message.get('display_texts',[]))==2
                and raw_message['display_texts'][0].endswith('的聊天记录')
                and len(raw_message['display_texts'][1])>=100
                and full_height>=bound*2
                and sum(message_key(r['message'])==message_key(raw_message)for r in rows)==1
                and sum(message_key(r['message'])==message_key(raw_message)for r in old_rows)==1)
            if not (rendered_forward_title(old['message'],raw_message) or unchanged_forward):continue
            anchors=[]
            for left in old_rows:
                if left is old or 'message' not in left or not left['message'].get('direction'):continue
                for right in rows:
                    if right is row or message_key(left['message'])!=message_key(right['message']):continue
                    if (left['index']-old['index'])*(right['index']-row['index'])<=0:continue
                    shift=content_top(right)-content_top(left)
                    if abs(shift-delta)<.006:anchors.append((left,right))
            if len(anchors)==1:matches.append(old)
        if len(matches)==1:
            row['rendered_message']=raw_message
            row['message']=dict(matches[0]['message'])
            row['title_motion_verified']=True
            row['continued_from_first']=matches[0]['index']==0
            row['title_full_height']=matches[0].get('title_full_height',matches[0]['box']['size'][1])
            page[row['index']]=row['message']


def same_rich_row(previous, current, body,previous_body=None):
    a, b = previous['box'], current['box']
    top_a=a['pos'][1]-a['size'][1]/2
    top_b=b['pos'][1]-b['size'][1]/2
    height=body['size'][1]
    labels=previous['message'].get('display_texts',[])
    fragments=current['message'].get('display_texts',[])
    if previous.get('edge_top') and previous['message']['direction'] is None and previous_body:
        fraction=previous_body.get('_safe_older_fraction',.044 if previous_body.get('_narrow_older')else .08)
        bound=2*fraction*previous_body['size'][1]*1.4+.01
        bottom_a=a['pos'][1]+a['size'][1]/2;bottom_b=b['pos'][1]+b['size'][1]/2
        return bool(previous['complete'] and labels and len(labels[0])>=100 and fragments
                    and fragments==labels[:len(fragments)]
                    and abs(a['pos'][0]-b['pos'][0])<.001 and abs(a['size'][0]-b['size'][0])<.001
                    and a['size'][1]>=bound*2 and top_b>=top_a-.002
                    and bottom_a<previous_body['pos'][1]+previous_body['size'][1]/2-.002
                    and .001<bottom_b-bottom_a<=bound)
    return (previous['complete'] and labels and fragments and len(labels[0])>=100
            and fragments==labels[:len(fragments)]
            and previous['message']['direction']==current['message']['direction']
            and abs(a['pos'][0]-b['pos'][0])<.001
            and abs(a['size'][0]-b['size'][0])<.001
            and .001 < top_b-top_a <= height*.25
            and previous.get('full_height',a['size'][1])>=height*.6)


def carry_rich_page(page, body, previous=None):
    rows=body.get('_rich_rows',[])
    carried=[]
    for row in rows:
        candidates=[old for old in (previous or {}).get('_rich_rows',[])
                    if same_rich_row(old,row,body,previous)
                    and sum(message_key(r['message'])[1:]==message_key(old['message'])[1:]
                            for r in (previous or {}).get('_rich_rows',[]))==1
                    and sum(message_key(r['message'])[1:]==message_key(row['message'])[1:]
                            for r in rows)==1]
        if len(candidates)==1:
            old=candidates[0]
            row['message']=dict(old['message'],direction=row['message']['direction']or old['message']['direction'])
            row['complete']=True
            row['full_height']=max(old.get('full_height',old['box']['size'][1]),row['box']['size'][1])
            row['continuous']=True
            row['continued_from_first']=old['index']==0
            page[row['index']]=dict(row['message'])
        elif not row['complete']:
            carried.append(row['index'])
            body['_deferred_bottom_card']=True
    # An unresolved fragment is not a new message. Only its later complete
    # observation can enter the ledger; boundaries still refuse the fragment.
    if carried:
        page[:]=[m for i,m in enumerate(page) if i not in carried]
        body['_rich_rows']=[dict(r,index=r['index']-sum(i<r['index'] for i in carried))
                            for r in rows if r['index'] not in carried]
        body['_history_rows']=[dict(r,index=r['index']-sum(i<r['index'] for i in carried))
                              for r in body.get('_history_rows',[]) if r['index'] not in carried]
    return page


def bridge_expanded_rich(page,body,neighbors,neighbor_body,evidence):
    """Remember neighbors lost only by a verified inline expansion.

    No text-only alias: the controlled tap must leave the same fully visible
    avatar/sender fixed, and reveal the exact pre-tap first text plus the known
    full mixed-content shape. Neighbors still need ordinary overlap evidence.
    This proof lasts for this one read, never in a durable checkpoint.
    """
    rows=body.get('_rich_rows',[])
    if len(page)!=1 or len(rows)!=1 or not neighbors:return
    row=rows[0];message=page[0]
    if (row['index']!=0 or not row['complete'] or row.get('avatar')!=evidence['avatar']
            or row.get('sender')!=evidence['sender']
            or message.get('display_texts',[])[:1]!=[evidence['prefix']]):return
    body['_expanded_neighbor_overlap']={'messages':neighbors,'body':neighbor_body,
                                        'message':dict(message)}


def merge_observed_older(older, newer, body):
    try:
        return merge_older(older,newer)
    except ReceiveError as exc:
        expansion=body.get('_expanded_neighbor_overlap')
        if (expansion and older==[expansion['message']]
                and str(exc)in ('chat_page_overlap_missing','chat_page_overlap_ambiguous')):
            # First prove where the pre-expansion neighbors sit. The complete
            # expanded first row then precedes that proven same occurrence.
            rest=merge_observed_older(expansion['messages'],newer,expansion['body'])
            return older+rest
        if str(exc)!='chat_page_overlap_ambiguous' or not older or not newer:
            raise
        def compatible(a,b):
            return (message_key(a)[1:]==message_key(b)[1:]
                    and (a['direction'] is None or b['direction'] is None or a['direction']==b['direction']))
        matches=[r for r in body.get('_rich_rows',[]) if r.get('continuous') and r.get('continued_from_first')
                 and r['index']==len(older)-1 and r['complete']
                 and compatible(r['message'],older[-1]) and compatible(older[-1],newer[0])]
        matches += [r for r in body.get('_history_rows',[])
                    if r.get('title_motion_verified') and r.get('continued_from_first')
                    and r['index']==len(older)-1
                    and message_key(r['message'])==message_key(older[-1])==message_key(newer[0])]
        if len(matches)!=1 or sum(compatible(m,newer[0])for m in older)!=1:
            raise
        return older+newer[1:]
