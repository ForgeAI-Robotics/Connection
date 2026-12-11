"""User-defined image-half arm selection; no physical arm detection required."""
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import math
import time
import uuid


def vlm_coordinate_space(model):
    return 'normalized_1000' if model.lower().startswith('qwen3-vl') else 'normalized_1'


def normalize_vlm_answer(answer, model):
    if not isinstance(answer, dict) or answer.get('target_found') is not True:
        return answer
    space = answer.get('bbox_coordinate_space', vlm_coordinate_space(model))
    if space not in ('normalized_1', 'normalized_1000'):
        raise ValueError('INVALID_BBOX_COORDINATE_SPACE')
    if space == 'normalized_1':
        return answer
    box = answer.get('target_bbox')
    if not isinstance(box, list) or len(box) != 4:
        raise ValueError('INVALID_TARGET_BOX')
    if any(type(value) is not int or not 0 <= value <= 1000 for value in box):
        raise ValueError('INVALID_VISUAL_REFERENCE')
    return dict(answer, target_bbox=[value / 1000 for value in box],
                bbox_coordinate_space='normalized_1')


def choose_arm(answer, frame, target_description, *, now=None):
    now=now or datetime.now(timezone.utc)
    if not isinstance(answer,dict) or answer.get('target_found') is not True:
        raise ValueError('VLM_TARGET_UNCONFIRMED')
    confidence=answer.get('target_confidence')
    if type(confidence) not in (int,float) or not math.isfinite(confidence) or not .85<=confidence<=1:
        raise ValueError('VLM_CONFIDENCE_TOO_LOW')
    def point(value):
        if not isinstance(value,list) or len(value)!=2 or any(type(x) not in (int,float) or not math.isfinite(x) or not 0<=x<=1 for x in value):
            raise ValueError('INVALID_VISUAL_REFERENCE')
        return value
    box=answer.get('target_bbox')
    if not isinstance(box,list) or len(box)!=4:raise ValueError('INVALID_TARGET_BOX')
    a,b=point(box[:2]),point(box[2:])
    if a[0]>=b[0] or a[1]>=b[1]:raise ValueError('INVALID_TARGET_BOX')
    center=[(a[i]+b[i])/2 for i in (0,1)]
    width,height=frame.get('width'),frame.get('height')
    if any(type(v) is not int or v<=0 for v in (width,height)):raise ValueError('IMAGE_DIMENSIONS_REQUIRED')
    # Explicit user convention in the supplied image, without camera mirroring.
    if math.isclose(center[0], .5, rel_tol=0, abs_tol=1e-12):raise ValueError('TARGET_ON_IMAGE_MIDLINE')
    selected='left' if center[0]<.5 else 'right'
    stamp=datetime.fromisoformat(str(frame.get('captured_at','')).replace('Z','+00:00'))
    if stamp.tzinfo is None or not 0<=(now-stamp).total_seconds()<=15:raise ValueError('SELECTION_FRAME_STALE')
    if not frame.get('frame_id') or not frame.get('robot_serial'):raise ValueError('FRAME_IDENTITY_MISSING')
    return dict(arm=selected,frame=deepcopy(frame),vlm=deepcopy(answer),target_description=target_description,
                target_center_normalized=center,image_split_x=.5,selection_basis='USER_IMAGE_HORIZONTAL_HALF',
                reachability_verified=False,selected_at=now.isoformat())


class RealVision:
    def __init__(self,camera,vlm):
        self.camera,self.vlm=camera,vlm
        self.last_observation=None
        self.last_image=None
    def observe(self,request,after):
        boundary=datetime.fromisoformat(after.replace('Z','+00:00'));deadline=time.monotonic()+2
        while True:
            metadata,jpeg=self.camera.capture(expected_robot_serial=self.vlm['robot_serial'])
            if datetime.fromisoformat(metadata['captured_at'].replace('Z','+00:00'))>boundary:break
            if time.monotonic()>=deadline:raise ValueError('NO_NEW_HEAD_FRAME_AFTER_TASK_BOUNDARY')
            time.sleep(.04)
        self.last_observation=None;self.last_image=jpeg
        import base64,os
        from openai import OpenAI
        if not self.vlm.get('base_url') or not self.vlm.get('model'):raise ValueError('TIANJI_VLM_NOT_CONFIGURED')
        key=os.environ.get(self.vlm.get('token_env','TIANJI_VLM_TOKEN'),'')
        if not key:raise ValueError('TIANJI_VLM_CREDENTIAL_MISSING')
        client=OpenAI(base_url=self.vlm['base_url'],api_key=key,timeout=self.vlm.get('timeout_sec',30),max_retries=0)
        coordinate_space=vlm_coordinate_space(self.vlm['model'])
        scale_description='integer coordinates from 0 to 1000' if coordinate_space=='normalized_1000' else 'coordinates from 0 to 1'
        prompt=('Identify only the target: '+request['object_description']+'. Leave these objects untouched: '+', '.join(request.get('leave_untouched',[]))+'. '
                'Locate the target in the supplied image. Robot arms and grippers do not need to be visible. '
                'If the target is occluded, ambiguous, or uncertain, report target_found=false. '
                'Return JSON only: target_found, target_confidence, target_bbox [x1,y1,x2,y2], bbox_coordinate_space, reason. '
                f'Use {scale_description} relative to the supplied image, with x increasing left to right. '
                f'Set bbox_coordinate_space to "{coordinate_space}". Do not return pixel coordinates. '
                'Do not mirror the image or select an arm. Do not execute actions.')
        response=client.chat.completions.create(model=self.vlm['model'],temperature=0,max_tokens=700,
            extra_body=self.vlm.get('extra_body',{}),
            messages=[dict(role='user',content=[dict(type='text',text=prompt),dict(type='image_url',image_url=dict(url='data:image/jpeg;base64,'+base64.b64encode(jpeg).decode()))])])
        text=response.choices[0].message.content.strip()
        if text.startswith('```'):text=text.split('\n',1)[1].rsplit('```',1)[0].strip()
        answer=json.loads(text)
        self.last_observation=dict(frame=deepcopy(metadata),answer=deepcopy(answer),model=self.vlm['model'])
        selection=choose_arm(normalize_vlm_answer(answer,self.vlm['model']),metadata,request['object_description'])
        selection['vlm_raw_answer']=deepcopy(answer)
        selection['image_sha256']=hashlib.sha256(jpeg).hexdigest()
        return selection,jpeg


class FixtureVision:
    def observe(self,request,after):
        side=request.get('fixture_target_side','right')
        x={'left':.2,'right':.8,'ambiguous':.5}.get(side,.5)
        answer=dict(target_found=True,target_confidence=.99,target_bbox=[x-.03,.47,x+.03,.53],
                    reason='Explicit nonphysical fixture')
        frame=dict(frame_id='fixture-'+uuid.uuid4().hex,captured_at=datetime.now(timezone.utc).isoformat(),robot_serial='tianji-offline-fixture',width=1280,height=720,simulated=True)
        return choose_arm(answer,frame,request['object_description']),b''
