class NoSaleMic extends AudioWorkletProcessor {
  constructor() {
    super();
    this.samples = new Float32Array(2048);
    this.used = 0;
    this.done = false;
    this.port.onmessage = event => {
      if (event.data === "stop") {
        this.done = true;
        this.flush();
        this.port.postMessage({done:true});
      }
    };
  }
  flush() {
    if (!this.used) return;
    const block = this.samples.slice(0, this.used);
    this.port.postMessage({block}, [block.buffer]);
    this.used = 0;
  }
  process(inputs) {
    if (this.done) return false;
    const channel = inputs[0]?.[0];
    if (channel) {
      for (let i=0;i<channel.length;i++) {
        this.samples[this.used++] = channel[i];
        if (this.used === this.samples.length) this.flush();
      }
    }
    return true;
  }
}
registerProcessor("nosale-mic", NoSaleMic);
