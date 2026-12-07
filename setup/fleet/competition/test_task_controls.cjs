"use strict";

const assert = require("node:assert/strict");
const test = require("node:test");
const {readFileSync} = require("node:fs");
const {join} = require("node:path");
const {runInNewContext} = require("node:vm");

const source = readFileSync(join(__dirname,"task-controls.js"),"utf8");
const drive = readFileSync(join(__dirname,"drive.js"),"utf8");
const flush = () => new Promise(setImmediate);

function fixture(role, initialServices, handler = async () => ({success:true,message:'Сервис ответил'}),
  component = 'rtkTaskControls') {
  const values = [];
  const effects = [];
  let pendingEffects;
  const calls = [];
  const timers = new Map();
  let nextTimer = 1;
  let index;
  const context = {
    rtkServices:initialServices,
    callService(name,data) {
      calls.push({name,data});
      return handler(name);
    }
  };
  const react = {
    useState(initial) {
      const current = index++;
      if(!Object.hasOwn(values,current)) values[current] = typeof initial === 'function' ? initial() : initial;
      return [values[current],value => {
        values[current] = typeof value === 'function' ? value(values[current]) : value;
      }];
    },
    useRef(initial) {
      const current = index++;
      if(!Object.hasOwn(values,current)) values[current] = {current:initial};
      return values[current];
    },
    useEffect(setup,deps) {
      const current = index++;
      const previous = effects[current];
      if(previous && deps.every((value,i) => Object.is(value,previous.deps[i]))) return;
      pendingEffects.push(() => {
        previous?.cleanup?.();
        effects[current] = {deps,cleanup:setup()};
      });
    }
  };
  const jsx = (type,props) => ({type,props});
  const document = Object.assign(new EventTarget(), {documentElement:{dataset:{role}},hidden:false});
  const create = runInNewContext(source+'\n'+drive+'\n'+component,{
    a:react,t:{jsx,jsxs:jsx},
    document,
    setTimeout(callback) {
      const id = nextTimer++;
      timers.set(id,callback);
      return id;
    },
    clearTimeout(id) {timers.delete(id);}
  });
  const render = () => {
    index = 0;
    pendingEffects = [];
    const tree = create({context,role});
    for(const apply of pendingEffects) apply();
    return tree;
  };
  const getButtons = () => render().props.children[0].props.children.filter(Boolean);
  return {
    calls,context,
    mount:render,
    setHidden(hidden) {
      document.hidden = hidden;
      document.dispatchEvent(new Event('visibilitychange'));
    },
    buttons:() => getButtons().map(button => button.props.children),
    button:label => getButtons().find(button => button.props.children === label).props,
    status:() => render().props.children[1].props.children,
    advertise(values) {
      context.rtkServices = values;
      context.rtkOnServices?.(values);
    },
    unmount() {for(const effect of effects) effect?.cleanup?.();},
    expire() {
      for (const [id, callback] of [...timers]) {
        if (timers.delete(id)) callback();
      }
    }
  };
}

test('hidden desks skip camera and mapping status requests', async () => {
  for (const [component, services] of [
    ['rtkCameraView',['/camera/view/status']],
    ['rtkMappingControls',['/mapping/status','/camera/status']],
  ]) {
    const ui = fixture('city', services, async () => ({success:true,message:'{}'}), component);
    ui.setHidden(true);
    ui.mount();
    ui.expire();
    await flush();
    assert.deepEqual(ui.calls,[]);
    ui.setHidden(false);
    await flush();
    assert.deepEqual(ui.calls.map(call => call.name), services);
    ui.setHidden(true);
    ui.expire();
    await flush();
    assert.deepEqual(ui.calls.map(call => call.name), services);
    ui.unmount();
  }
});

test('city start does not use a legacy or snow endpoint', async () => {
  const ui = fixture('city',['/navigation/start','/navigation/reset_start','/competition/snow/start']);
  assert.deepEqual(Array.from(ui.buttons()),['Старт','Стоп']);
  assert.equal(ui.button('Старт').disabled,true);
  assert.match(ui.status(),/Мегаполис.*не подключена/);
  ui.button('Старт').onClick();
  await flush();
  assert.equal(ui.calls.length,0);
  ui.advertise(['/competition/city/start','/navigation/start']);
  assert.equal(ui.button('Старт').disabled,false);
  ui.button('Старт').onClick();
  await flush();
  assert.equal(ui.calls.length,1);
  assert.equal(ui.calls[0].name,'/competition/city/start');
  assert.equal(JSON.stringify(ui.calls[0].data),'{}');
  assert.equal(ui.status(),'Команда старта принята.');
});

test('snow offers only inspection reset and retains keyboard stop', async () => {
  const ui = fixture('snow',['/inspection/reset','/competition/snow/start','/navigation/stop','/teleop/stop'],
    async name => name === '/inspection/reset'
      ? {success:false,message:'Не удалось сохранить сброс отчёта'} : {success:true});
  assert.deepEqual(Array.from(ui.buttons()),['Сбросить осмотр']);
  ui.button('Сбросить осмотр').onClick();
  await flush();
  assert.match(ui.status(),/Не удалось сохранить сброс отчёта/);
  await ui.context.rtkTaskStop();
  assert.deepEqual(ui.calls.map(call => call.name),['/inspection/reset','/teleop/stop','/navigation/stop']);
  assert.match(ui.status(),/Стоп запрошен/);
});

test('unadvertised and undecodable responses remain distinct from success', async () => {
  const city = fixture('city',['/competition/city/start'],async () => {
    throw new Error('Tried to call service that has not been advertised before.');
  });
  const ui = fixture('snow',['/inspection/reset'],async () => {
    return {success:false,message:'{"private":"transport details"}'};
  });
  city.button('Старт').onClick();
  await flush();
  assert.equal(city.status(),'Старт. Служба не подключена.');
  ui.button('Сбросить осмотр').onClick();
  await flush();
  assert.equal(ui.status(),'Сброс осмотра. Робот отклонил команду.');
  delete ui.context.callService;
  assert.equal(ui.button('Сбросить осмотр').disabled,true);
});

test('stop calls known channels and its acknowledgement survives a late start response', async () => {
  let reply;
  const ui = fixture('city',['/competition/city/start','/navigation/stop','/teleop/stop'],
    async name => name === '/competition/city/start' ? new Promise(resolve => {reply = resolve;}) : {success:true});
  ui.button('Старт').onClick();
  assert.equal(ui.button('Старт').disabled,true);
  assert.equal(ui.button('Стоп').disabled,false);
  ui.button('Стоп').onClick();
  await flush();
  assert.deepEqual(ui.calls.map(call => call.name),
    ['/competition/city/start','/teleop/stop','/navigation/stop']);
  assert.match(ui.status(),/Стоп запрошен.*по телеметрии/);
  reply({success:true});
  await flush();
  assert.match(ui.status(),/Стоп запрошен.*по телеметрии/);
});

test('missing stop channel is disclosed and timeout never resends start', async () => {
  const ui = fixture('city',['/competition/city/start'],async name => {
    if(name === '/competition/city/start') return new Promise(() => {});
    return {success:false,message:'Ошибка драйвера'};
  });
  ui.button('Старт').onClick();
  ui.expire();
  await flush();
  assert.match(ui.status(),/Ответ не получен/);
  assert.equal(ui.button('Старт').disabled,true);
  ui.button('Старт').onClick();
  ui.button('Стоп').onClick();
  await flush();
  assert.deepEqual(ui.calls.map(call => call.name),['/competition/city/start','/teleop/stop']);
  assert.equal(ui.status(),'Шасси: Ошибка драйвера');
});

test('Space clears input once, calls the latest stop, and detaches on cleanup', async () => {
  const ui = fixture('city',['/teleop/stop']);
  const order = [];
  ui.context.rtkClear = () => order.push('clear');
  const service = ui.context.callService;
  ui.context.callService = (name, args) => {
    order.push(name);
    return service(name,args);
  };
  assert.equal(ui.button('Стоп').className,'stop');
  const old = ui.context.rtkTaskStop;
  ui.advertise(['/teleop/stop','/navigation/stop']);
  ui.status();
  assert.notEqual(ui.context.rtkTaskStop,old);
  const pending = ui.context.rtkTaskStop();
  await ui.context.rtkTaskStop();
  await pending;
  assert.deepEqual(order,['clear','/teleop/stop','/navigation/stop']);
  ui.unmount();
  assert.equal(ui.context.rtkTaskStop,undefined);
});

test('positive STOP replies clear an uncertain start without automatic replay', async () => {
  const ui = fixture('city',['/competition/city/start','/teleop/stop'],async name => {
    if(name === '/competition/city/start') return new Promise(() => {});
    return {success:true};
  });
  ui.button('Старт').onClick();
  ui.expire();
  await flush();
  assert.equal(ui.button('Старт').disabled,true);
  await ui.context.rtkTaskStop();
  assert.equal(ui.button('Старт').disabled,false);
  assert.deepEqual(ui.calls.map(call => call.name),['/competition/city/start','/teleop/stop']);
});

test('a late timeout after a positive STOP does not lock a new start', async () => {
  const ui = fixture('city',['/competition/city/start','/teleop/stop'],async name => {
    if(name === '/competition/city/start') return new Promise(() => {});
    return {success:true};
  });
  ui.button('Старт').onClick();
  await ui.context.rtkTaskStop();
  ui.expire();
  await flush();
  assert.equal(ui.button('Старт').disabled,false);
  assert.match(ui.status(),/Стоп запрошен/);
});
test('Teleop service updates accept strings, appear after mount, and clean up their own callback', () => {
  const ui = fixture('city',undefined);
  assert.equal(ui.button('Старт').disabled,true);
  const update = ui.context.rtkOnServices;
  assert.equal(typeof update,'function');

  ui.advertise([{name:'/competition/city/start'},null]);
  assert.equal(ui.button('Старт').disabled,true);
  assert.equal(ui.context.rtkOnServices,update);

  ui.advertise(['/competition/city/start',false,'','/competition/city/start']);
  assert.equal(ui.button('Старт').disabled,false);
  assert.equal(ui.context.rtkOnServices,update);

  ui.advertise('/competition/city/start');
  assert.equal(ui.button('Старт').disabled,true);
  ui.unmount();
  assert.equal(ui.context.rtkOnServices,undefined);
});

test('snow map reset uses the current pose service and waits for a live scan', async () => {
  const services = ['/mapping/status','/mapping/start','/mapping/finish'];
  let lidarReady = false;
  const ui = fixture('snow',services,async name => ({success:true,message:JSON.stringify({
    state:name === '/mapping/reset' ? 'recording' : 'idle', lidar_ready:lidarReady,
  })}),'rtkMappingControls');
  ui.buttons();
  await flush();
  const reset = 'Сбросить карту и старт';
  assert.equal(ui.button(reset).disabled,true);
  assert.equal(ui.button('Начать карту').disabled,true);
  ui.button(reset).onClick();
  assert.deepEqual(ui.calls.map(call => call.name),['/mapping/status']);

  lidarReady = true;
  ui.advertise([...services,'/mapping/reset']);
  ui.expire();
  await flush();
  assert.equal(ui.button(reset).disabled,false);
  ui.button(reset).onClick();
  ui.button(reset).onClick();
  assert.equal(ui.button(reset).disabled,true);
  await flush();
  assert.deepEqual(ui.calls.map(call => call.name),['/mapping/status','/mapping/status','/mapping/reset']);
  assert.equal(ui.button('Завершить карту').disabled,false);
});

test('service callback cleanup does not remove a replacement owner', () => {
  const ui = fixture('snow',[]);
  assert.equal(ui.button('Сбросить осмотр').disabled,true);
  const replacement = () => {};
  ui.context.rtkOnServices = replacement;
  ui.unmount();
  assert.equal(ui.context.rtkOnServices,replacement);
});

test('capture controls allow separate recordings or start and end both services', async () => {
  const map = '/mapping/', camera = '/camera/';
  const actions = [map+'start', map+'finish', camera+'record/start', camera+'record/stop'];
  let mapState = 'idle', cameraState = 'idle';
  const ui = fixture('city',[map+'status',camera+'status',...actions],async name => {
    if (name === actions[0]) mapState = 'recording';
    if (name === actions[1]) mapState = 'done';
    if (name === actions[2]) cameraState = 'recording';
    if (name === actions[3]) cameraState = 'idle';
    return {success:true,message:JSON.stringify({state:name.startsWith(map) ? mapState : cameraState})};
  },'rtkMappingControls');
  ui.buttons();
  await flush();
  for (const [label, expected] of [
    ['Начать карту', [actions[0]]],
    ['Завершить карту', [actions[1]]],
    ['Начать видео', [actions[2]]],
    ['Завершить видео', [actions[3]]],
    ['Начать карту и видео', [actions[2], actions[0]]],
    ['Завершить карту и видео', [actions[3], actions[1]]],
  ]) {
    const from = ui.calls.length;
    assert.equal(ui.button(label).disabled,false);
    ui.button(label).onClick();
    await flush();
    assert.deepEqual(ui.calls.slice(from).map(call => call.name),expected);
  }
});

test('combined capture closes only its new video if the lidar recorder refuses to start', async () => {
  const services = ['/mapping/status','/mapping/start','/mapping/finish','/camera/status','/camera/record/start','/camera/record/stop'];
  const ui = fixture('snow',services,async name => {
    if (name === '/mapping/start') return {success:false,message:'C1 занят'};
    return {success:true,message:JSON.stringify({state:name.endsWith('start') ? 'recording' : 'idle'})};
  },'rtkMappingControls');
  ui.buttons();
  await flush();
  ui.button('Начать карту и видео').onClick();
  await flush();
  assert.deepEqual(ui.calls.slice(2).map(call => call.name),
    ['/camera/record/start','/mapping/start','/camera/record/stop']);
});

test('combined capture keeps the video when the map start acknowledgement is lost', async () => {
  const services = ['/mapping/status','/mapping/start','/mapping/finish','/camera/status','/camera/record/start','/camera/record/stop'];
  const ui = fixture('snow',services,async name => {
    if (name === '/mapping/start') return new Promise(() => {});
    return {success:true,message:JSON.stringify({state:name.endsWith('start') ? 'recording' : 'idle'})};
  },'rtkMappingControls');
  ui.buttons();
  await flush();
  ui.button('Начать карту и видео').onClick();
  await flush();
  ui.expire();
  await flush();
  assert.equal(ui.calls.some(call => call.name === '/camera/record/stop'),false);
  assert.equal(ui.button('Завершить видео').disabled,false);
});
