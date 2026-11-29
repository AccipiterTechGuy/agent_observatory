#!/usr/bin/env python3
"""Patch a 'Talking 3D Model' (Aria) standalone export into a LumenCore avatar.

Re-runnable: each new design-platform export → one command → a ready avatar.
  - NAME on the fly: greeting reads ?name= URL param, else the default below.
    e.g. lumencore_avatar.html            -> "I'm LumenCore"
         lumencore_avatar.html?name=Nova  -> "I'm Nova"
  - HEAD auto-load: on open, fetches heads/<head>/{model,sleeping}.glb into the avatar's
    hidden file inputs (?head=<slug> picks the folder; default 'lumencore').

Usage: patch_avatar.py <input.html> <default_name> <output.html>
"""
import sys, re

inp, name, out = sys.argv[1], sys.argv[2], sys.argv[3]
html = open(inp, encoding="utf-8").read()

# 1) inject config + head auto-loader at the very top of <head> (runs before the app code):
#    AVATAR_NAME = ?name= URL param, else the default; auto-loader feeds the head GLBs on open.
autoload = r'''<script>
/* LumenCore head auto-loader: feeds heads/<head>/{model,sleeping}.glb into the avatar's file inputs on open */
(function(){
  var who=new URLSearchParams(location.search).get("head")||"lumencore";
  var M="heads/"+who+"/model.glb", S="heads/"+who+"/sleeping.glb", done=false;
  function feed(inp,url,name){
    return fetch(url).then(function(r){if(!r.ok)throw new Error(url+" "+r.status);return r.arrayBuffer();}).then(function(b){
      var dt=new DataTransfer(); dt.items.add(new File([b],name,{type:"model/gltf-binary"}));
      inp.files=dt.files;
      inp.dispatchEvent(new Event("input",{bubbles:true}));
      inp.dispatchEvent(new Event("change",{bubbles:true}));
      console.log("[autoload] fed "+name);
    });
  }
  function go(){
    if(done)return;
    var i=document.querySelectorAll('input[type=file][accept*=".glb"]');
    if(!i.length)return;
    done=true;
    feed(i[0],M,"model.glb").then(function(){if(i[1])return feed(i[1],S,"sleeping.glb");})
      .catch(function(e){console.warn("[autoload] failed",e);done=false;});
  }
  var n=0,t=setInterval(function(){if(++n>80||done)clearInterval(t);else go();},250);
})();
</script>'''
cfg = f'<head><script>window.AVATAR_NAME=new URLSearchParams(location.search).get("name")||{name!r};</script>' + autoload
html, nc = re.subn(r"<head>", cfg, html, count=1)

# 2) rewire the greeting "...I'm <NAME>. Ask me anything..." (an escaped JS string in the embedded
#    app code) to splice in window.AVATAR_NAME instead of a baked name.
def rewire(_m):
    return f'I\'m \\"+(window.AVATAR_NAME||\\"{name}\\")+\\". Ask me anything'
html, ng = re.subn(r"I'm \w+\. Ask me anything", rewire, html)

open(out, "w", encoding="utf-8").write(html)
print(f"head-config injected: {nc} | greeting rewired: {ng} | default name={name!r} | ?name= overrides")
print("wrote", out)
