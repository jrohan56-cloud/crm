// Shows notifications on your phone. Keeps nothing offline.
self.addEventListener("install",()=>self.skipWaiting());
self.addEventListener("activate",e=>e.waitUntil(self.clients.claim()));
self.addEventListener("push",e=>{let d={};try{d=e.data.json()}catch(_){}
  e.waitUntil(self.registration.showNotification(d.title||"CRM",{body:d.body||"",tag:d.tag||undefined,renotify:!!d.tag,icon:"/icon.png",data:{url:d.url||"#whatsapp"}}))});
self.addEventListener("notificationclick",e=>{e.notification.close();const u=(e.notification.data||{}).url||"#whatsapp";
  e.waitUntil(self.clients.matchAll({type:"window",includeUncontrolled:true}).then(w=>{if(w.length){w[0].postMessage({open:u});return w[0].focus()}return self.clients.openWindow("/"+u)}))});
