import asyncio,json,httpx,math,time
from contextvars import ContextVar
from zeuscode_combo import advisor_gateway as gateway
from zeuscode_combo import hermes_bridge,recovery_runtime
from dataclasses import asdict
hermes_events=[]
provider_events=[]
recovery_trace={'turns':[],'result':None}
_real_run=recovery_runtime.run
async def observed_run(request,call,**kwargs):
    async def observed_call(turn):
        recovery_trace['turns'].append(asdict(turn))
        return await call(turn)
    result=await _real_run(request,observed_call,**kwargs)
    recovery_trace['result']=asdict(result)
    return result
recovery_runtime.run=observed_run
def record_scope(entry,envelope):
    request=envelope.get('request',{})
    if isinstance(request,dict) and isinstance(request.get('goal'),str):
        entry['goal_sha256']=gateway.hashlib.sha256(request['goal'].encode()).hexdigest()
        entry['task_id']=request.get('task_id')
        entry['output_format']=request.get('output_format')
    entry['reviewed_alternative_sha256']=[gateway.hashlib.sha256(candidate['text'].encode()).hexdigest()
        for candidate in envelope.get('reviewed_alternatives',[])]
    if 'json_root_types' in envelope:
        entry['json_root_types']=envelope['json_root_types']
def record_reply(entry,text):
    keys=(gateway.GATEWAY_KEY.read_text().strip(),gateway.DEEPSEEK_KEY.read_text().strip())
    try:
        recovery_runtime._check_credentials(text,keys)
    except ValueError:
        entry['reply_capture']='sensitive'
        return
    try:
        reply=gateway.check_runtime.loads(text)
        if not isinstance(reply,dict):
            raise ValueError('Protocol reply is not an object')
        entry['wire_fields_order']=list(reply)
        entry['reply']={name:reply[name] for name in ('status','text','artifact','reason','issues','checks') if name in reply}
    except (ValueError,TypeError):
        entry['reply_capture']='invalid_json'
        entry['content_type']=type(text).__name__
        entry['content_length']=len(text) if isinstance(text,str) else None
        entry['content_empty']=not text.strip() if isinstance(text,str) else text is None

def scalar_number(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))

def record_profile(entry,profile):
    captured={}
    if isinstance(profile,dict):
        if type(profile.get('enable_thinking')) is bool:
            captured['enable_thinking']=profile['enable_thinking']
        if profile.get('reasoning_effort') in ('none','minimal','low','medium','high','xhigh'):
            captured['reasoning_effort']=profile['reasoning_effort']
        if type(profile.get('max_tokens')) is int:
            captured['max_tokens']=profile['max_tokens']
        if scalar_number(profile.get('read_timeout')):
            captured['read_timeout']=profile['read_timeout']
    entry['request_profile']=captured

def record_usage(entry,usage):
    captured={}
    if isinstance(usage,dict):
        for field in ('prompt_tokens','completion_tokens','total_tokens','reasoning_tokens'):
            value=usage.get(field)
            if field == 'reasoning_tokens' and value is None:
                details=usage.get('completion_tokens_details')
                if isinstance(details,dict):
                    value=details.get(field)
            if scalar_number(value):
                captured[field]=value
    entry['token_usage']=captured

def record_child_receipt(entry,data):
    # Inspect only this plan's existing bounded stdout; never persist its raw bytes.
    if not isinstance(data,bytes) or len(data)>65536:
        entry['child_receipt_capture']='unobserved'
        return
    try:
        receipt=json.loads(data)
    except (ValueError,TypeError,RecursionError):
        entry['child_receipt_capture']='invalid'
        return
    if not isinstance(receipt,dict):
        entry['child_receipt_capture']='invalid'
        return
    entry['child_receipt_capture']='observed'
    entry['request_profile_source']='hermes_child_outbound_request'
    record_profile(entry,receipt.get('request_profile'))
    record_usage(entry,receipt.get('token_usage'))
    if type(receipt.get('model_calls')) is int:
        entry['child_model_calls']=receipt['model_calls']
    if receipt.get('finish_reason') in ('stop','length','tool_calls','content_filter','function_call'):
        entry['finish_reason']=receipt['finish_reason']
    observed=receipt.get('reasoning_observed')
    characters=receipt.get('reasoning_characters')
    if type(observed) is bool and type(characters) is int and characters>=0:
        entry['reasoning_observed']=observed
        entry['reasoning_characters']=characters
        entry['reasoning_capture']='provider_field'

_plan_observation=ContextVar('candidate_plan_observation',default=None)
_bridge_asyncio=hermes_bridge.asyncio

class ObservedChild:
    def __init__(self,process,entry):
        self.process=process
        self.entry=entry

    def __getattr__(self,name):
        return getattr(self.process,name)

    async def communicate(self,*args,**kwargs):
        result=await self.process.communicate(*args,**kwargs)
        record_child_receipt(self.entry,result[0])
        return result

class BridgeAsyncio:
    def __getattr__(self,name):
        return getattr(_bridge_asyncio,name)

    async def create_subprocess_exec(self,*args,**kwargs):
        process=await _bridge_asyncio.create_subprocess_exec(*args,**kwargs)
        entry=_plan_observation.get()
        if (entry is not None and args == ('/opt/zeuscode/hermes/bin/python','-IB',
                                           str(gateway.Path(hermes_bridge.__file__).resolve()))):
            return ObservedChild(process,entry)
        return process

# Replace only this module's asyncio reference, not asyncio's global factory.
hermes_bridge.asyncio=BridgeAsyncio()

_real_plan=hermes_bridge.plan
async def observed_plan(topic,key):
    start=time.monotonic()
    entry={'component':'Hermes/Qwen','phase':json.loads(topic).get('phase'),'completed':False,
           'reasoning_capture':'unobserved','request_profile':{},'token_usage':{}}
    record_scope(entry,json.loads(topic))
    hermes_events.append(entry)
    observation_token=_plan_observation.set(entry)
    try:
        result=await _real_plan(topic,key)
        entry['completed']=True
        if entry.get('child_model_calls') == 1:
            entry['confirmed_model_posts']=1
        record_reply(entry,result)
        return result
    finally:
        _plan_observation.reset(observation_token)
        entry['seconds']=round(time.monotonic()-start,3)
hermes_bridge.plan=observed_plan

class ApprovedProviders(httpx.AsyncHTTPTransport):
    async def handle_async_request(self,request):
        if not ((request.url.scheme == 'http' and request.url.host == '127.0.0.1' and request.url.port == 18080) or (request.url.scheme == 'https' and request.url.host == 'api.deepseek.com' and request.url.port in (None,443))):
            raise PermissionError('Unapproved provider endpoint')
        entry={'component':'DeepSeek' if request.url.host=='api.deepseek.com' else 'Qwen','method':request.method,'path':request.url.path,'completed':False,
               'request_profile_source':'outbound_http_request','request_profile':{},
               'reasoning_capture':'unobserved','token_usage':{}}
        try:
            request_body=json.loads(request.content)
            if isinstance(request_body,dict):
                template=request_body.get('chat_template_kwargs')
                timeout=request.extensions.get('timeout')
                record_profile(entry,{
                    'enable_thinking':template.get('enable_thinking') if isinstance(template,dict) else None,
                    'reasoning_effort':request_body.get('reasoning_effort'),
                    'max_tokens':request_body.get('max_tokens'),
                    'read_timeout':timeout.get('read') if isinstance(timeout,dict) else None,
                })
                thinking=request_body.get('thinking')
                if isinstance(thinking,dict) and thinking.get('type') in ('enabled','disabled'):
                    entry['request_thinking_type']=thinking['type']
            envelope=json.loads(request_body['messages'][-1]['content'])
            entry['phase']=envelope.get('phase')
            record_scope(entry,envelope)
        except (ValueError,TypeError,KeyError,IndexError):
            entry['phase']=None
        provider_events.append(entry)
        response=await super().handle_async_request(request)
        entry.update(completed=True,http=response.status_code)
        if response.status_code == 200:
            try:
                raw=await response.aread()
                body=json.loads(raw)
                choice=body['choices'][0]
                record_usage(entry,body.get('usage'))
                reasoning=choice['message'].get('reasoning_content')
                if isinstance(reasoning,str):
                    entry['reasoning_observed']=bool(reasoning)
                    entry['reasoning_characters']=len(reasoning)
                    entry['reasoning_capture']='provider_field'
                entry['finish_reason']=choice.get('finish_reason')
                record_reply(entry,choice['message'].get('content'))
            except (ValueError,KeyError,IndexError,TypeError):
                entry['reply_capture']='invalid_response'
        return response
async def exercise(goal):
    started=time.monotonic()
    async with httpx.AsyncClient(transport=ApprovedProviders(retries=0),timeout=605,trust_env=False) as upstream:
        app=gateway.create_app(client=upstream)
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app,raise_app_exceptions=False),base_url='http://candidate',timeout=605) as client:
            payload={'model':'ZEUSCODE','stream':False,'messages':[{'role':'user','content':goal}]}
            protocol_steps=[]
            for step in range(2):
                response=await client.post('/v1/chat/completions',headers={'Authorization':'Bearer '+gateway.GATEWAY_KEY.read_text().strip()},json=payload)
                try: body=response.json()
                except ValueError: body={'unparsed':response.text[:1000]}
                protocol_steps.append({'http':response.status_code,'response':body})
                status=body.get('zeuscode_status',{})
                if step == 0 and response.status_code == 200 and status.get('status') == 'needs_confirmation' and status.get('reason') == 'text_share':
                    message=body['choices'][0]['message']
                    if message.get('tool_calls') or message.get('role') != 'assistant':
                        raise ValueError('Unexpected action in text-only consent')
                    payload['messages'].extend([message,{'role':'user','content':'Разрешаю передачу текста'}])
                else:
                    break
            record={'goal':goal,'http':response.status_code,'surface':'candidate_asgi','participation_requested':'joint','external_calls_blocked':False,'elapsed_seconds':round(time.monotonic()-started,3),'response':body,'hermes_events':hermes_events,'provider_events':provider_events,'protocol_steps':protocol_steps,'recovery_trace':recovery_trace}
            if globals().get('CAPTURE_ID'):
                record['capture_id']=CAPTURE_ID
                gateway.Path('candidate-result-'+CAPTURE_ID+'.json').write_text(json.dumps(record,ensure_ascii=False,allow_nan=False),encoding='utf-8')
            print(json.dumps(record,ensure_ascii=False,allow_nan=False))
