// Uses the Foxglove client and ROS 2 serializers from the version-pinned bundle.
function rtkControlLink(url, distro, onLost, modules, onReady) {
  const {Client, MessageWriter, MessageReader, parse} = modules;
  const topic = "/teleop/cmd_vel";
  const topicType = "geometry_msgs/msg/TwistStamped";
  const stopType = "std_srvs/srv/Trigger";
  const encodeStop = new MessageWriter([{definitions:[]}]);
  const stringType = "std_msgs/msg/String";
  const stringWriter = new MessageWriter([{definitions:[{name:"data",type:"string",isComplex:false,isArray:false}]}]);
  function makeTwistWriter({datatypes}) {
    const root = datatypes.get(topicType);
    if (!root) throw new Error("Missing TwistStamped schema");
    const nested = [...datatypes.values()].filter(type => type !== root);
    return new MessageWriter([{definitions:root.definitions}, ...nested]);
  }
  let connection, retry, closed = false, calls = 0;
  const ready = () => Boolean(connection?.stop && connection.accepted &&
    connection.ws.readyState === WebSocket.OPEN &&
    [Client.SUPPORTED_SUBPROTOCOL, "foxglove.sdk.v1"].includes(connection.ws.protocol));

  function reset(link) {
    if (connection !== link) return;
    connection = undefined;
    clearTimeout(link.deadline);
    if (link.pending) {
      clearTimeout(link.pending.timer);
      link.pending.reject(new Error("Канал управления прерван"));
    }
    link.client.close();
    onLost();
    if (!closed) retry = setTimeout(connect, 1000);
  }

  function connect() {
    const ws = new WebSocket(url, [Client.SUPPORTED_SUBPROTOCOL, "foxglove.sdk.v1"]);
    const client = new Client({ws});
    const link = {ws, client};
    connection = link;
    link.deadline = setTimeout(() => reset(link), 5000);
    const serviceReady = () => {
      if (!ready()) return;
      clearTimeout(link.deadline);
      onReady?.();
    };
    client.on("error", () => reset(link));
    client.on("close", () => reset(link));
    client.on("serverInfo", info => {
      if (connection !== link) return;
      if (!info.sessionId || info.metadata?.ROS_DISTRO !== distro ||
          !["clientPublish", "services"].every(kind => info.capabilities?.includes(kind)) ||
          !info.supportedEncodings?.includes("cdr")) return reset(link);
      if (link.accepted && link.accepted !== info.sessionId) return reset(link);
      link.accepted = info.sessionId;
      serviceReady();
    });
    client.on("advertiseServices", services => {
      if (connection !== link) return;
      for (const [name,key] of [["/teleop/stop","stop"],["/navigation/stop","navigationStop"]]) {
        const stop = services.find(service => service.name === name);
        if (!stop) continue;
        const valid = stop.type === stopType &&
          [["request", "Request"], ["response", "Response"]].every(([field, suffix]) =>
            stop[field]?.encoding === "cdr" && stop[field].schemaEncoding === "ros2msg" &&
            stop[field].schemaName === stopType + "_" + suffix);
        if (!valid || !Number.isInteger(stop.id) || stop.id < 0 ||
            typeof stop.request.schema !== "string" || stop.request.schema.trim()) {
          if (key === "stop") reset(link);
          continue;
        }
        try {
          const definition = parse(stop.response.schema, {ros2:true});
          const fields = definition[0]?.definitions?.map(({name,type,isArray}) => [name,type,Boolean(isArray)]);
          if (definition.length !== 1 || JSON.stringify(fields) !==
              JSON.stringify([["success","bool",false],["message","string",false]])) throw Error("Неверная схема остановки");
          link[key] = {id:stop.id, reader:new MessageReader(definition)};
          serviceReady();
        } catch {
          if (key === "stop") reset(link);
        }
      }
    });
    client.on("unadvertiseServices", ids => {
      if (link.stop && ids.includes(link.stop.id)) reset(link);
      if (link.navigationStop && ids.includes(link.navigationStop.id)) delete link.navigationStop;
    });
    const reply = (result, failed) => {
      const pending = link.pending;
      if (!pending || result.callId !== pending.id || result.serviceId !== pending.serviceId) return;
      link.pending = undefined;
      clearTimeout(pending.timer);
      try {
        if (failed || result.encoding !== "cdr") throw new Error("Стоп не подтверждён");
        pending.resolve(pending.reader.readMessage(result.data));
      } catch (error) {
        pending.reject(error);
      }
    };
    client.on("serviceCallResponse", result => reply(result, false));
    client.on("serviceCallFailure", result => reply(result, true));
  }

  connect();
  return {
    ready,
    advertise(type, options) {
      if (type !== topicType || !ready() || connection.channel !== undefined)
        throw new Error("Канал управления не готов");
      const link = connection;
      link.writer = makeTwistWriter(options);
      link.channel = link.client.advertise({topic, encoding:"cdr", schemaName:topicType});
    },
    publish(message) {
      const link = connection;
      if (!ready() || link.channel === undefined) throw new Error("Канал управления не готов");
      if (link.ws.bufferedAmount > 1024) {
        reset(link);
        throw new Error("Канал управления перегружен");
      }
      link.client.sendMessage(link.channel, link.writer.writeMessage(message));
    },
    unadvertise() {
      const link = connection;
      if (link?.channel === undefined) return;
      link.client.unadvertise(link.channel);
      link.channel = undefined;
    },
    openSnowRoute() {
      const link = connection;
      if (!ready() || link.channel === undefined || !link.navigationStop) throw Error("Нет канала навигации и СТОП");
      const ids = [];
      const drop = () => {
        if (connection === link) for (const id of ids) link.client.unadvertise(id);
        ids.length = 0;
      };
      try {
        for (const topic of ["/navigation/lease","/navigation/snow_route"]) {
          ids.push(link.client.advertise({topic,encoding:"cdr",schemaName:stringType}));
        }
      } catch (error) {
        drop();
        throw error;
      }
      const send = (index,data) => {
        if (connection !== link || !ready() || !link.navigationStop || link.channel === undefined
            || ids.length !== 2 || link.ws.bufferedAmount > 1024) throw Error("Навигационный канал прервался");
        link.client.sendMessage(ids[index], stringWriter.writeMessage({data}));
      };
      return {pulse: data => send(0,data), start: data => send(1,data), close:drop};
    },
    stop(navigation = false) {
      if (!ready() || connection.pending || (navigation && !connection.navigationStop)) return Promise.reject(new Error("Канал управления не готов"));
      const link = connection;
      const service = navigation ? link.navigationStop : link.stop;
      const bytes = encodeStop.writeMessage({});
      const callId = ++calls;
      return new Promise((resolve, reject) => {
        const timer = setTimeout(() => {
          link.pending = undefined;
          reject(new Error("Нет подтверждения остановки"));
        }, 2000);
        link.pending = {id:callId, serviceId:service.id, timer, reader:service.reader, resolve, reject};
        try {
          link.client.sendServiceCallRequest({serviceId:service.id, callId, encoding:"cdr",
            data:new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength)});
        } catch {
          reset(link);
        }
      });
    },
    close() {
      closed = true;
      clearTimeout(retry);
      if (connection) reset(connection);
    }
  };
}
