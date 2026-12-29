// A short-lived signal stream for a visible human browser, never a message
// transcript or a task notification mechanism. Every refresh still performs
// the normal authenticated room GET. No waiting work survives cancellation.
const CHECK_MS = 2500;
const MAX_CHECKS = 6;
const encoder = new TextEncoder();

export function createRoomEventStream({after,readCursor,isActive,wait=ms=>new Promise(resolve=>setTimeout(resolve,ms))}) {
  if(!Number.isSafeInteger(after)||after<0||
     typeof readCursor!=="function"||typeof isActive!=="function"||typeof wait!=="function")
    throw new TypeError("Invalid room watch");
  let checks=0,cancelled=false;
  return new ReadableStream({
    start(controller) { controller.enqueue(encoder.encode(": connected\n\n")); },
    async pull(controller) {
      const finish=(event,data)=>{
        if(cancelled)return;
        controller.enqueue(encoder.encode("event: "+event+"\ndata: "+data+"\n\n"));
        controller.close();
      };
      try {
        if(checks>0)await wait(CHECK_MS);
        if(cancelled)return;
        if(!await isActive()) {finish("check","verify");return;}
        if(cancelled)return;
        const cursor=await readCursor();
        if(cancelled)return;
        if(!Number.isSafeInteger(cursor)||cursor<0)throw new Error("Invalid room cursor");
        checks++;
        if(cursor!==after){finish("refresh","changed");return;}
        if(checks>=MAX_CHECKS){finish("check","verify");return;}
        controller.enqueue(encoder.encode(": waiting\n\n"));
      }catch {
        finish("check","verify");
      }
    },
    cancel() {cancelled=true;}
  });
}
