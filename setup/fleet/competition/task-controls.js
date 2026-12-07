// Loaded inside the version-pinned Lichtblick Teleop module, next to rtkControls.
const rtkTaskMissions = {
  city: {start:'/competition/city/start', title:'Мегаполис'},
  snow: {start:'/competition/snow/start', title:'Ледяной вызов'}
};

function rtkTaskMessage(value) {
  if(typeof value !== 'string') return '';
  const message = value.trim().replace(/\s+/g,' ');
  return /^[\[{]/.test(message) ? '' : message.slice(0,160);
}

async function rtkTaskRequest(context, name) {
  let timer;
  try {
    const response = await Promise.race([
      name === '/teleop/stop' && context.rtkControlStop
        ? context.rtkControlStop() : context.callService(name, {}),
      new Promise(resolve => {timer = setTimeout(() => resolve(null), 6000);})
    ]);
    if(response === null) return {state:'unknown', note:'Ответ не получен. Проверь состояние робота.'};
    const note = rtkTaskMessage(response?.message);
    if(response?.success === true) return {state:'accepted', note};
    if(response?.success === false) return {state:'rejected', note:note || 'Робот отклонил команду.'};
    return {state:'unknown', note:'Не удалось подтвердить команду.'};
  } catch(error) {
    if(/not been advertised/.test(error?.message ?? '')) {
      return {state:'unavailable', note:'Служба не подключена.'};
    }
    return {state:'unknown', note:'Нет подтверждения от робота.'};
  } finally {
    clearTimeout(timer);
  }
}

function rtkTaskServiceNames(value) {
  return Array.isArray(value) ? [...new Set(value.filter(name => typeof name === 'string' && name))] : [];
}

function rtkTaskControls({context,role,hideMissionButtons=false}) {
  const [discovery,setDiscovery] = a.useState(() => ({context,names:rtkTaskServiceNames(context.rtkServices)}));
  a.useEffect(() => {
    // Teleop alone owns onRender and forwards RenderState.services here.
    const update = value => {
      const names = rtkTaskServiceNames(value);
      setDiscovery(previous => previous.context === context && previous.names.length === names.length
        && previous.names.every((name,index) => name === names[index]) ? previous : {context,names});
    };
    context.rtkOnServices = update;
    update(context.rtkServices);
    return () => {if(context.rtkOnServices === update) delete context.rtkOnServices;};
  }, [context]);

  const mission = Object.hasOwn(rtkTaskMissions,role) ? rtkTaskMissions[role] : null;
  const [message,setMessage] = a.useState('');
  const [busy,setBusy] = a.useState(false);
  const [stopping,setStopping] = a.useState(false);
  const [uncertain,setUncertain] = a.useState(false);
  const actions = a.useRef({command:null, stop:null});
  a.useEffect(() => {
    setMessage('');
    setBusy(false);
    setStopping(false);
    setUncertain(false);
    return () => {actions.current = {command:null, stop:null};};
  }, [context,role]);

  const connected = typeof context.callService === 'function';
  const advertised = name => discovery.context === context && discovery.names.includes(name);
  const canStart = Boolean(mission && connected && advertised(mission.start));
  const canReset = connected && advertised('/inspection/reset');
  const idleNote = !connected ? 'Ждём связи с роботом.' :
    role !== 'snow' && !hideMissionButtons && !canStart && mission ? 'Служба старта «'+mission.title+'» не подключена.' : '';

  const command = async (name, label, expected) => {
    const current = actions.current;
    if(current.command || current.stop || !connected || !advertised(name)) return;
    if(name === mission.start && uncertain) return;
    const ticket = {ignored:false, stopped:false};
    current.command = ticket;
    setBusy(true);
    setMessage(label+'…');
    const result = await rtkTaskRequest(context,name);
    if(actions.current !== current) return;
    current.command = null;
    setBusy(false);
    if(name === mission.start && result.state === 'unknown' && !ticket.stopped) setUncertain(true);
    if(!ticket.ignored) {
      setMessage(result.state === 'accepted' ? expected : label+'. '+result.note);
    }
  };

  const stop = async () => {
    const current = actions.current;
    if(current.stop) return;
    context.rtkClear?.();
    if(!connected && !context.rtkControlStop) {
      setMessage('Нет связи с роботом. Стоп не отправлен.');
      return;
    }
    current.stop = true;
    const pending = current.command;
    if(pending) pending.ignored = true;
    setStopping(true);
    setMessage('Запрашиваем остановку…');
    const [chassis,navigation] = await Promise.all([
      rtkTaskRequest(context,'/teleop/stop'),
      connected && advertised('/navigation/stop') ? rtkTaskRequest(context,'/navigation/stop') : null
    ]);
    if(actions.current !== current) return;
    current.stop = null;
    setStopping(false);
    if(chassis.state === 'accepted' && (!navigation || navigation.state === 'accepted')) {
      if(pending) pending.stopped = true;
      setUncertain(false);
      setMessage('Стоп запрошен. Проверь остановку по телеметрии.');
    } else {
      const parts = [];
      if(chassis.state !== 'accepted') parts.push('Шасси: '+chassis.note);
      if(navigation && navigation.state !== 'accepted') parts.push('Навигация: '+navigation.note);
      if(navigation?.state === 'accepted') parts.push('Отмена навигации запрошена.');
      if(chassis.state === 'accepted') parts.push('Стоп шасси запрошен.');
      setMessage(parts.join(' '));
    }
  };

  a.useEffect(() => {
    if(!mission) return;
    context.rtkTaskStop = stop;
    return () => {if(context.rtkTaskStop === stop) delete context.rtkTaskStop;};
  }, [context,mission,stop]);

  if(!mission || (hideMissionButtons && !message && !idleNote)) return null;
  const style = {
    font:'inherit', padding:'4px 7px', border:'1px solid #687789',
    borderRadius:4, background:'#29333f', color:'#edf3fa'
  };
  return t.jsxs('div',{style:{marginTop:6},children:[
    t.jsxs('div',{role:'group','aria-label':'Действия оператора',style:{display:'flex',gap:6,flexWrap:'wrap'},children:[
      role !== 'snow' && !hideMissionButtons && t.jsx('button',{type:'button',style,disabled:!canStart || busy || stopping || uncertain,
        title:uncertain ? 'Проверь результат предыдущего старта.' : !canStart ? idleNote : undefined,
        onClick:() => void command(mission.start,'Старт','Команда старта принята.'),children:'Старт'}),
      role !== 'snow' && !hideMissionButtons && t.jsx('button',{type:'button',className:'stop',style:{...style,background:'#643640'},disabled:!connected || stopping,
        onClick:() => void stop(),children:'Стоп'}),
      role === 'snow' && !hideMissionButtons && t.jsx('button',{type:'button',style,disabled:!canReset || busy || stopping,
        title:!canReset ? 'Служба сброса осмотра не подключена.' : undefined,
        onClick:() => void command('/inspection/reset','Сброс осмотра','Осмотр сброшен. Начат новый отчёт.'),
        children:'Сбросить осмотр'})
    ]}),
    t.jsx('div',{role:'status',style:{overflowWrap:'anywhere',paddingTop:3},children:message || idleNote})
  ]});
}
