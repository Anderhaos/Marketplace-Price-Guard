(() => {
  "use strict";
  const mic = document.getElementById("smart-mic");
  if (!mic) return;
  const form = document.getElementById("smart-command");
  const field = form.querySelector('textarea[name="question"]');
  const submit = form.querySelector('button[type="submit"]');
  const consent = document.getElementById("smart-voice-consent");
  const status = document.getElementById("smart-voice-status");
  const cancel = document.getElementById("smart-voice-cancel");
  const LIMIT = 12, RATE = 16000;
  let phase = "idle", generation = 0, stream, context, node, source, mute, timer, watchdog, controller;
  let chunks = [], count = 0;
  const say = text => {status.textContent = text;};
  const supported = window.isSecureContext && navigator.mediaDevices?.getUserMedia
    && window.AudioContext && window.AudioWorkletNode && window.crypto?.randomUUID;
  if (!supported) {
    mic.disabled = true;
    say("Микрофон недоступен в этом браузере. Введите команду текстом.");
    return;
  }
  function ui(next) {
    phase = next;
    mic.setAttribute("aria-pressed", String(next === "recording"));
    mic.setAttribute("aria-label", next === "recording" ? "Закончить запись" : "Записать голосовую команду");
    mic.title = mic.getAttribute("aria-label");
    mic.disabled = next === "opening" || next === "stopping" || next === "recognizing";
    cancel.hidden = next === "idle";
    if (form.getAttribute("aria-busy") !== "true") submit.disabled = next !== "idle";
  }
  function release() {
    clearTimeout(timer);clearTimeout(watchdog);
    timer = watchdog = undefined;
    if (node) {node.port.onmessage = null; try {node.disconnect();} catch (_) {}}
    if (source) try {source.disconnect();} catch (_) {}
    if (mute) try {mute.disconnect();} catch (_) {}
    stream?.getTracks().forEach(track => track.stop());
    if (context && context.state !== "closed") context.close().catch(()=>{});
    stream = context = node = source = mute = undefined;
  }
  function abort(message) {
    generation++;
    controller?.abort();controller = undefined;
    release();chunks=[];count=0;
    ui("idle");say(message || "");
  }
  function wav(blocks, total, inputRate) {
    // Average each source interval rather than decimating single samples.
    // 16 kHz canonical PCM mono WAV, never more than 12 seconds.
    const n = Math.min(RATE*LIMIT, Math.floor(total*RATE/inputRate));
    const input = new Float32Array(total);
    let offset=0;
    for(const b of blocks){input.set(b,offset);offset+=b.length;}
    const out=new ArrayBuffer(44+n*2), dv=new DataView(out);
    const str=(at,s)=>{for(let i=0;i<s.length;i++)dv.setUint8(at+i,s.charCodeAt(i));};
    str(0,"RIFF");dv.setUint32(4,36+n*2,true);str(8,"WAVE");str(12,"fmt ");
    dv.setUint32(16,16,true);dv.setUint16(20,1,true);dv.setUint16(22,1,true);
    dv.setUint32(24,RATE,true);dv.setUint32(28,RATE*2,true);
    dv.setUint16(32,2,true);dv.setUint16(34,16,true);str(36,"data");dv.setUint32(40,n*2,true);
    for(let i=0;i<n;i++){
      const lo=Math.floor(i*inputRate/RATE), hi=Math.min(total,Math.max(lo+1,Math.floor((i+1)*inputRate/RATE)));
      let sum=0;for(let j=lo;j<hi;j++)sum+=input[j];
      const v=Math.max(-1,Math.min(1,sum/(hi-lo)));
      dv.setInt16(44+i*2,Math.round(v<0?v*32768:v*32767),true);
    }
    return out;
  }
  async function send(gen, inputRate) {
    if(gen!==generation || phase!=="stopping") return;
    const raw=wav(chunks,count,inputRate);
    release();chunks=[];count=0;
    if(!consent.checked || raw.byteLength<6444){abort("Запись слишком короткая или согласие отозвано.");return;}
    ui("recognizing");say("Распознавание…");
    const ctl=new AbortController();controller=ctl;
    watchdog=setTimeout(()=>{if(gen===generation)abort("Распознавание не ответило. Введите команду текстом или повторите.");},30000);
    try {
      const r=await fetch(mic.dataset.url,{method:"POST",credentials:"same-origin",cache:"no-store",
        signal:ctl.signal,headers:{"Content-Type":"audio/wav",
          "X-CSRFToken":form.querySelector('[name="csrfmiddlewaretoken"]').value,
          "X-Store-ID":form.querySelector('[name="store_id"]').value,
          "X-Voice-Consent":"1","X-Voice-Request-ID":crypto.randomUUID()},body:raw});
      const data=await r.json();
      if(gen!==generation)return;
      if(!r.ok||typeof data.transcript!=="string"||!data.transcript.trim()||data.transcript.length>400)
        throw new Error(typeof data.error==="string"?data.error:"Речь не распознана.");
      field.value=data.transcript;field.focus();
      abort("Проверьте текст команды и нажмите «Отправить».");
    } catch(e) {
      if(gen===generation)abort(e.message==="Failed to fetch"?"Нет соединения. Введите команду текстом.":String(e.message||"Не удалось распознать речь.").slice(0,180));
    }
  }
  function stop() {
    if(phase!=="recording")return;
    ui("stopping");say("Завершение записи…");
    clearTimeout(timer);
    const gen=generation, rate=context.sampleRate;
    // Stop physical capture immediately; processor flushes its last bounded block.
    stream?.getTracks().forEach(t=>t.stop());
    node.port.postMessage("stop");
    watchdog=setTimeout(()=>{if(gen===generation)send(gen,rate);},350);
  }
  async function start() {
    if(phase!=="idle")return;
    if(!consent.checked){say("Подтвердите отправку записи.");consent.focus();return;}
    const gen=++generation;chunks=[];count=0;
    ui("opening");say("Доступ к микрофону…");
    try {
      const captured=await navigator.mediaDevices.getUserMedia({audio:{channelCount:1,echoCancellation:true,noiseSuppression:true},video:false});
      if(gen!==generation){captured.getTracks().forEach(t=>t.stop());return;}
      stream=captured;context=new AudioContext();
      await context.audioWorklet.addModule("/static/smart-voice-worklet.js?v=1");
      if(gen!==generation)return;
      const rate=context.sampleRate;
      if(rate<16000||rate>192000)throw new Error("Неподдерживаемая частота микрофона.");
      source=context.createMediaStreamSource(stream);
      node=new AudioWorkletNode(context,"nosale-mic",{numberOfInputs:1,numberOfOutputs:1,outputChannelCount:[1]});
      mute=context.createGain();mute.gain.value=0;
      node.port.onmessage=e=>{
        if(gen!==generation)return;
        if(e.data.done){send(gen,rate);return;}
        if(!["recording","stopping"].includes(phase))return;
        const b=e.data.block;
        if(!(b instanceof Float32Array))return;
        const rest=Math.max(0,rate*LIMIT-count);
        if(rest){const trimmed=b.length>rest?b.slice(0,rest):b;chunks.push(trimmed);count+=trimmed.length;}
        if(count>=rate*LIMIT)stop();
      };
      node.onprocessorerror=()=>{if(gen===generation)abort("Ошибка микрофона. Введите команду текстом.");};
      source.connect(node);node.connect(mute);mute.connect(context.destination);
      await context.resume();
      if(gen!==generation)return;
      ui("recording");say("Запись… нажмите микрофон ещё раз (до 12 сек.).");
      stream.getTracks().forEach(t=>t.addEventListener("ended",()=>{if(gen===generation&&phase==="recording")abort("Микрофон отключён.");}));
      timer=setTimeout(stop,LIMIT*1000);
    } catch(e) {
      if(gen===generation)abort(e.name==="NotAllowedError"?"Доступ к микрофону не разрешён. Введите команду текстом.":"Микрофон недоступен. Введите команду текстом.");
    }
  }
  mic.addEventListener("click",()=>phase==="recording"?stop():start());
  cancel.addEventListener("click",()=>abort("Запись отменена."));
  consent.addEventListener("change",()=>{if(!consent.checked&&phase!=="idle")abort("Согласие отозвано.");});
  form.addEventListener("smart-command-submit",()=>abort(""));
  window.addEventListener("pagehide",()=>abort(""));
  document.addEventListener("visibilitychange",()=>{if(document.hidden&&phase!=="idle")abort("Запись остановлена.");});
})();
