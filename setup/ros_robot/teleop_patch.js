// Local fix for the bundled standard Teleop: stamped commands and focused keyboard input.
function rtkSetup(context) {
  const advertise = context.advertise?.bind(context), publish = context.publish?.bind(context);
  const definition = (name, fields) => ({name, definitions: fields.map(([field, type]) =>
    ({name: field, type, isComplex: type.includes('/'), isArray: false}))});
  const schemas = new Map([
    ['builtin_interfaces/msg/Time', definition('builtin_interfaces/msg/Time', [['sec','int32'],['nanosec','uint32']])],
    ['std_msgs/msg/Header', definition('std_msgs/msg/Header', [['stamp','builtin_interfaces/msg/Time'],['frame_id','string']])],
    ['geometry_msgs/msg/Vector3', definition('geometry_msgs/msg/Vector3', [['x','float64'],['y','float64'],['z','float64']])],
    ['geometry_msgs/msg/Twist', definition('geometry_msgs/msg/Twist', [['linear','geometry_msgs/msg/Vector3'],['angular','geometry_msgs/msg/Vector3']])],
    ['geometry_msgs/msg/TwistStamped', definition('geometry_msgs/msg/TwistStamped', [['header','std_msgs/msg/Header'],['twist','geometry_msgs/msg/Twist']])],
  ]);
  const save = context.saveState?.bind(context);
  context.rtkSpeed = Number.isFinite(context.initialState?.rtkMaxSpeed)
    ? Math.max(0, Math.min(3.5, context.initialState.rtkMaxSpeed)) : 1;
  context.saveState = state => {context.rtkSavedState = state; return save?.({...state, rtkMaxSpeed:context.rtkSpeed});};
  let previous = 0, clock, syncing;
  context.advertise = (topic, type, options) => topic === '/teleop/cmd_vel'
    ? advertise?.(topic, 'geometry_msgs/msg/TwistStamped', {datatypes: schemas})
    : advertise?.(topic, type, options);
  context.publish = (topic, message, physical = false) => {
    if (topic !== '/teleop/cmd_vel') return publish?.(topic, message);
    if (!clock || performance.now()-clock.midpoint>15000)
      throw new Error('Robot clock not synchronized; waiting for next probe');
    const milliseconds = Math.max(Math.round(clock.unix + performance.now() - clock.midpoint), previous + 1);
    previous = milliseconds;
    return publish?.(topic, {header: {frame_id: 'base_link', stamp: {
      sec: Math.floor(milliseconds / 1000), nanosec: (milliseconds % 1000) * 1000000}}, twist: {
      linear: {x:message.linear.x * (physical ? 1 : context.rtkSpeed), y:message.linear.y * context.rtkSpeed, z:0},
      angular: {x:0, y:0, z:message.angular.z * (physical ? 1 : context.rtkSpeed / 3.5 * Math.PI * 600/180)}
    }});
  };
  const probeClock = async () => {
    let best;
    for (let index=0; index<5; ++index) {
      try {
        const start=performance.now();
        const response=await fetch('/robot-time', {cache:'no-store',signal:AbortSignal.timeout(350)});
        if (!response.ok) continue;
        const data=await response.json(), end=performance.now(), rtt=end-start;
        if (Number.isFinite(data.unix) && rtt < 150 && (!best || rtt < best.rtt))
          best={unix:data.unix*1000, midpoint:(start+end)/2, rtt};
      } catch(error) { console.error('Robot clock probe failed', error); }
    }
    if(best) {
      if(clock && Math.abs((best.unix-best.midpoint)-(clock.unix-clock.midpoint))>40) previous=0;
      clock=best;
    }
    context.rtkOnClock?.(Boolean(clock && performance.now()-clock.midpoint<=15000));
  };
  const sync = () => {
    if(!syncing)syncing=probeClock().finally(()=>{syncing=undefined;});
    return syncing;
  };
  context.rtkSyncClock=sync;
  context.rtkClockReady=()=>Boolean(clock && performance.now()-clock.midpoint<=15000);
  return sync();
}

function rtkTwist(value) {
  const mask = value >= 64 ? value & 63 : 1 << [0,1,4,5][value];
  const bit = n => (mask >> n) & 1;
  let x = bit(0)-bit(1), y = bit(2)-bit(3);
  const norm = Math.max(1, Math.hypot(x,y));
  return {linear:{x:x/norm,y:y/norm,z:0}, angular:{x:0,y:0,z:bit(4)-bit(5)}};
}

function rtkEmit(context, action) {
  const mask = context.rtkKeys || 0;
  action(mask ? 64 | mask : undefined);
}

function rtkSetSpeed(context, value) {
  if(!Number.isFinite(value))return;
  context.rtkSpeed=Math.round(Math.max(0,Math.min(3.5,value))*100)/100;
  context.rtkOnSpeed?.(context.rtkSpeed);
  context.saveState?.(context.rtkSavedState||context.initialState||{});
}

function rtkKeyboard(root, action, context={}) {
  const keys = {KeyW:0, KeyS:1, KeyA:2, KeyD:3, ArrowLeft:4, ArrowRight:5};
  const manipulator = {KeyU:'up',KeyJ:'down',KeyI:'forward',KeyK:'back',KeyO:'open',KeyL:'close'};
  const held = new Set();
  root.tabIndex = 0;
  root.setAttribute('role', 'application');
  root.setAttribute('aria-label', 'Teleop: WASD движение, ←/→ поворот, ↑/↓ скорость, U/J вверх/вниз, I/K вперёд/назад, O/L захват, Space стоп');
  const focus = event => {if (!event.target?.closest?.('input,button')) root.focus({preventScroll:true});};
  const emit = () => {let mask=0;for(const code of held) mask |= 1 << keys[code];context.rtkKeys=mask;rtkEmit(context,action);};
  const stop = () => {held.clear();context.rtkKeys=0;action(undefined);
    context.rtkManipulatorGeneration=(context.rtkManipulatorGeneration||0)+1;
    if(context.rtkManipulatorActive)context.callService?.('/manipulator/stop',{}).catch(error=>context.rtkOnManipulator?.(error.message));};
  const down = event => {
    if (event.target?.matches?.('input:not([type="range"]),textarea,[contenteditable="true"]')) return;
    if (event.code === 'Space') {event.preventDefault();stop();return;}
    if(event.target?.matches?.('input') || event.ctrlKey || event.metaKey || event.altKey)return;
    if(['ArrowUp','ArrowDown'].includes(event.code)) {
      event.preventDefault();
      rtkSetSpeed(context,(context.rtkSpeed??1)+(event.code==='ArrowDown'?-.1:.1));
      return;
    }
    if(event.repeat)return;
    if(Object.hasOwn(manipulator,event.code)) {
      event.preventDefault();
      if(context.rtkManipulatorRequest)return;
      context.rtkManipulatorRequest=true;
      context.rtkManipulatorActive=true;
      const generation=context.rtkManipulatorGeneration||0;
      Promise.resolve().then(()=>{
        if(generation!==(context.rtkManipulatorGeneration||0))throw new Error('Команда руки отменена');
        if(!context.callService)throw new Error('Сервисы руки недоступны');
        return context.callService('/manipulator/'+manipulator[event.code],{});
      }).then(response=>{
        if(!response.success)throw new Error(response.message);
        context.rtkOnManipulator?.('Команда руки: '+manipulator[event.code]);
      }).catch(error=>context.rtkOnManipulator?.(error.message))
        .finally(()=>{context.rtkManipulatorRequest=false;});
      return;
    }
    if (Object.hasOwn(keys,event.code)) {event.preventDefault();held.add(event.code);emit();}
  };
  const up = event => {if (held.delete(event.code)) {event.preventDefault();emit();}};
  const leave = event => {if (!root.contains(event.relatedTarget)) stop();};
  const hidden = () => {if(document.hidden) stop();};
  const listeners = [[root,'pointerdown',focus],[root,'keydown',down],[root,'keyup',up],
    [root,'focusout',leave],[window,'blur',stop],[document,'visibilitychange',hidden]];
  for (const [target,name,handler] of listeners) target.addEventListener(name,handler);
  return () => {for(const [target,name,handler] of listeners) target.removeEventListener(name,handler);stop();};
}

function rtkManipulatorNeedsStop(status) {
  return status.state==='BUSY'||status.fault===true;
}

function rtkControls({context}) {
  const [speed,setSpeed] = a.useState(context.rtkSpeed), [media,setMedia] = a.useState({}), [note,setNote] = a.useState(''), [busy,setBusy] = a.useState(false);
  const [clockReady,setClockReady]=a.useState(context.rtkClockReady?.()??false);
  a.useEffect(()=>{
    context.rtkOnClock=setClockReady;
    setClockReady(context.rtkClockReady?.()??false);
    const timer=setInterval(()=>void context.rtkSyncClock?.(),5000);
    return ()=>{clearInterval(timer);delete context.rtkOnClock;};
  },[context]);
  const [manipulatorNote,setManipulatorNote]=a.useState('Рука: готова к командам');
  a.useEffect(()=>{context.rtkOnManipulator=setManipulatorNote;
    let alive=true;
    const poll=()=>context.callService?.('/manipulator/status',{}).then(response=>{
      if(!alive||!response.success)return;
      const value=JSON.parse(response.message);
      context.rtkManipulatorActive=rtkManipulatorNeedsStop(value);
      const error=value.error||value.previous_error||value.stop?.errors?.join('; ');
      setManipulatorNote('Рука: '+value.state+(error?' · '+error:''));
    }).catch(error=>{if(alive)setManipulatorNote(error.message);});
    poll();const timer=setInterval(poll,1000);
    return()=>{alive=false;clearInterval(timer);delete context.rtkOnManipulator;};
  },[context]);
  a.useEffect(()=>{context.rtkOnSpeed=setSpeed;return()=>{if(context.rtkOnSpeed===setSpeed)delete context.rtkOnSpeed;};},[context]);
  const call = async name => {
    if (!context.callService) throw new Error('Сервисы недоступны');
    const response = await context.callService('/camera/'+name, {});
    if (!response.success) throw new Error(response.message);
    return JSON.parse(response.message);
  };
  a.useEffect(()=>{
    let alive=true;
    const poll=()=>call('status').then(value=>{if(alive){setMedia(value);setNote('');}}).catch(error=>{if(alive)setNote(error.message);});
    poll();const timer=setInterval(poll,2000);
    return ()=>{alive=false;clearInterval(timer);};
  },[context]);
  const run=async name=>{setBusy(true);setNote('');try{setMedia(await call(name));}catch(error){setNote(error.message);}finally{setBusy(false);}};
  const recording=media.state==='recording', processing=media.state==='processing';
  const buttonStyle={font:'inherit',padding:'4px 7px',border:'1px solid #687789',borderRadius:4,background:'#29333f',color:'#edf3fa'};
  return t.jsxs('div',{style:{width:'100%',maxWidth:500,maxHeight:'100%',overflowY:'auto',fontSize:11,fontFamily:'system-ui,sans-serif'},children:[
    !clockReady&&t.jsx('div',{role:'status',children:'Сверяем часы с роботом. Движение пока заблокировано.'}),
    t.jsx('div',{style:{fontSize:14,fontWeight:600},children:`Макс. скорость: ${speed.toFixed(2)} м/с · ${Math.round(speed/3.5*600)}°/с`}),
    t.jsx('input',{'aria-label':'Максимальная скорость',type:'range',min:0,max:3.5,step:0.05,value:speed,style:{width:'100%'},onChange:event=>{
      rtkSetSpeed(context,Number(event.target.value));
    }}),
    t.jsx('div',{children:'W/S ход · A/D бок · ←/→ поворот · ↑/↓ скорость · Space стоп'}),
    t.jsx('div',{title:'Рука: шаг5мм за нажатие. Захват: импульс0.6с, усилие50%.',children:'U/J вверх/вниз · I/K вперёд/назад · O/L раскрыть/сжать'}),
    t.jsx('div',{role:'status',children:manipulatorNote}),
    t.jsxs('div',{style:{display:'flex',justifyContent:'center',gap:6,flexWrap:'wrap',marginTop:6},children:[
      t.jsx('button',{style:buttonStyle,disabled:busy||recording||processing,onClick:()=>run('record/start'),children:'Начать запись'}),
      t.jsx('button',{style:buttonStyle,disabled:busy||!recording,onClick:()=>run('record/stop'),children:'Завершить запись'}),
      t.jsx('button',{style:buttonStyle,disabled:busy||media.snapshot_busy,onClick:()=>run('snapshot'),children:'Снимок'})
    ]}),
    t.jsx('div',{role:'status',style:{overflowWrap:'anywhere',paddingTop:4},children:note||media.error||
      (recording?'● Запись':processing?'Подготовка MP4…':media.last_video?'Видео готово':'Запись выключена')}),
    media.last_video&&t.jsx('a',{href:media.last_video,target:'_blank',rel:'noreferrer',style:{color:'#79c3ff'},children:'Открыть MP4'}),
    media.last_snapshot&&t.jsx('div',{children:t.jsx('a',{href:media.last_snapshot,target:'_blank',rel:'noreferrer',style:{color:'#79c3ff'},children:'Открыть снимок'})})
  ]});
}
