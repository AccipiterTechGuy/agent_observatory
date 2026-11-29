/* LumenCore avatar controller — honest, de-bundled source (crew 2026-07-04_0002).
 *
 * This is the design-platform export's inline three.js controller (`class Component extends
 * DCLogic`, see shell_lab/extracted/avatar_controller.src.js) ported OFF the DC framework into a
 * plain class that owns its own <canvas>. What the export needed a monkey-patch for is folded in
 * here as first-class code; what only existed for the standalone demo is deleted AT SOURCE:
 *
 *   REMOVED  · the procedural placeholder BALL (headGroup sphere + eyes/brows/mouth) and the
 *              animate() !modelLoaded branch that drove it — the /talk product path has NO ball;
 *              while the real head loads the pane shows only the page backdrop.
 *            · the demo chrome (the DC <x-dc> markup: settings/status pills, waveform, mic circle).
 *            · the demo auto-cycle (startCycle/toThinking/toSpeaking/endCycle) + its mount timer.
 *            · the cross-frame IndexedDB persistence (openDB/saveBlob/restoreSavedModel) — the
 *              per-head-determinism patch is now true BY ABSENCE: each frame loads only its ?head.
 *            · the manual-upload UI (file pickers, drag-drop, closed-pose blend) — see shell_lab
 *              README "Decision": v2 is the product shell; the original file stays as the playground.
 *   FOLDED IN (first-class):
 *            · name injection (?name=) — window.AVATAR_NAME (set in the page <head>).
 *            · head auto-load (?head= + heads/<slug>/head.json {model,sleeping} + ~5-min retry +
 *              deferred sleeping mesh) — autoload().
 *            · parent phase bridge (postMessage holo-phase -> setPhase; long_idle -> sleeping) —
 *              installPhaseBridge(); manual-engage is the DEFAULT (there is no demo cycle to kill).
 *            · talking speakStart NaN guard — setPhase() stamps speakStart on entry to 'talking'.
 *
 * three.js r128 + GLTFLoader are vendored locally (vendor/) and loaded before this file, so there
 * is NO runtime CDN dependency (the export fetched GLTFLoader from a CDN on every load).
 * The gate-critical 3D math (fit/centre, morph detection, computeJaw rig, tongue/cavity, the
 * animate() mouth/jaw/blink + per-status motion + sleeping swap) is ported VERBATIM.
 */
(function () {
  "use strict";

  // Ship values for what were the DC `data-props` (the demo's live tweak UI is gone).
  var OPTS = {
    accentColor: '#7aa2ff', showHalo: false, mouthMode: 'auto',
    // jawCloseScale 0.35 -> 0.5: with the corner crack gone the lips can seal fully at rest
    jawStrength: 0.17, jawCloseScale: 0.5, showTongue: true, tongueColor: '#5cd1c8'
  };

  // Heads live at <root>/head_animator/heads/. Derive <root> from our own URL so the shell works
  // whether it is served at /head_animator/shell_lab/... (the observatory) or from another root.
  function headsBase() {
    var m = location.pathname.match(/^(.*\/head_animator\/)/);
    return m ? m[1] + 'heads/' : 'heads/';
  }

  class Avatar {
    constructor(canvas, container) {
      this.canvas = canvas;
      this.container = container;
      this.opts = OPTS;

      // jaw-open params (fractions of mesh bbox); jawStrength opt overrides openMax (radians).
      this.jawParams = { mouthBelowNose: 0.10, hingeAboveNose: 0.05, hingeZ: 0.18, feather: 0.045, frontStart: 0.46, frontEnd: 0.78, openMax: 0.18, innerScale: 0.965,
        openMouthBelowNose: 0.06, lowerLipBelowNose: 0.12, closeFeather: 0.16, closeFrontStart: 0.18, closeFrontEnd: 0.46, closeHingeAboveNose: 0.05, closeHingeZ: 0.08, closeRest: 0.075,
        // head.json mouth.chin < 1: the jaw motion is full down to chinLipDepth below the lower-lip
        // top (the whole lower lip keeps its shape), then fades over chinFeather (fractions of head
        // height) to the chin's share in the groove above the chin.
        chinLipDepth: 0.075, chinFeather: 0.025 };
      this.jawMode = 'open';

      this.phase = 'idle';
      this.speakStart = 0;              // NaN-guard: always finite before 'talking' animates
      this.mouthOpen = 0.12;            // vestigial rest value the mouth-closed probe reads (stays at rest)
      this.mouthOpenNorm = 0;
      // REAL-AUDIO lip-sync (item 7): the parent taps ITS lane's playing TTS with a Web-Audio
      // analyser and posts the live RMS envelope (holo-mouth). When one is fresh we drive the mouth
      // from it — the mouth tracks the ACTUAL speech, not a synthetic curve. speechAmp() below stays
      // ONLY as the fallback for the browser-speechSynthesis path (no analyser -> no envelope).
      this.extMouth = 0;                // last external envelope mapped to 0..1 (from the lane's analyser)
      this.extMouthAt = -1e9;           // clock time of that post; stale => fall back to speechAmp()
      this.eyeLook = 0;
      this.browRaise = 0;
      this.blinkStart = -10;
      this.nextBlink = 1.5;
      this.lastT = 0;
      this.modelLoaded = false;
      this.sleepLoaded = false;
      this.mouthMorphs = [];
      this.blinkMorphs = [];
      this.blendActive = false;         // the manual closed-pose blend is gone; procedural jaw only
      this.lastBlendV = -1;
      this.proceduralJaw = false;
      this.lastJawAngle = -1;
    }

    // Status sink — the demo's on-screen status text is gone; keep model-load warnings visible in
    // the console and stash the last note for debugging. (Replaces the DC setState UI calls.)
    note(o) {
      if (o && o.loadError) console.warn('[avatar]', o.loadError);
      this.status = Object.assign(this.status || {}, o || {});
    }

    // GLTFLoader is vendored + loaded before this file, so this resolves immediately. No CDN.
    ensureGLTF() {
      return (window.THREE && THREE.GLTFLoader)
        ? Promise.resolve()
        : Promise.reject(new Error('GLTFLoader unavailable (vendor/GLTFLoader.js failed to load)'));
    }

    /* ---------- three.js scene ---------- */
    initThree() {
      const accent = new THREE.Color(this.opts.accentColor || '#7aa2ff');
      const canvas = this.canvas;
      const cont = this.container;
      const w = cont.clientWidth, h = cont.clientHeight;

      const renderer = new THREE.WebGLRenderer({ canvas, antialias: true, alpha: true });
      renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
      renderer.setSize(w, h, false);
      renderer.setClearColor(0x000000, 0);
      renderer.outputEncoding = THREE.sRGBEncoding;
      this.renderer = renderer;

      const scene = new THREE.Scene();
      this.scene = scene;
      const camera = new THREE.PerspectiveCamera(38, w / h, 0.1, 100);
      camera.position.set(0, -0.42, 5.5);   // larger face fills the frame; mouth above the mic
      camera.lookAt(0, -0.42, 0);
      this.camera = camera;

      scene.add(new THREE.HemisphereLight(0x9fb4dd, 0x141821, 0.9));
      const key = new THREE.DirectionalLight(0xffffff, 1.15);
      key.position.set(2.5, 3.5, 4);
      scene.add(key);
      const fill = new THREE.DirectionalLight(0xbcd0ff, 0.4);
      fill.position.set(-3, 1, 2);
      scene.add(fill);
      const accentLight = new THREE.PointLight(accent.getHex(), 1.1, 14);
      accentLight.position.set(-3, 0.6, 2.2);
      scene.add(accentLight);
      this.accentLight = accentLight;

      // NO placeholder character: the procedural sphere-head (the "ball") is removed at source.
      // Until a real GLB head is applied, the scene is empty and the pane shows the page backdrop.

      // model holder
      this.modelGroup = new THREE.Group();
      scene.add(this.modelGroup);

      // second holder for a dedicated "sleeping" mesh (swapped in for that status)
      this.sleepGroup = new THREE.Group();
      this.sleepGroup.visible = false;
      scene.add(this.sleepGroup);

      // reactive ring
      const ringMat = new THREE.MeshStandardMaterial({ color: accent, emissive: accent, emissiveIntensity: 0.5, roughness: 0.4, metalness: 0.3 });
      const ring = new THREE.Mesh(new THREE.TorusGeometry(1.62, 0.022, 16, 140), ringMat);
      ring.position.set(0, 0, -0.25);
      ring.visible = !!this.opts.showHalo; // halo off by default
      scene.add(ring);
      this.ring = ring;

      this.clock = new THREE.Clock();
      const resize = () => {
        const W = cont.clientWidth, H = cont.clientHeight;
        renderer.setSize(W, H, false);
        camera.aspect = W / H; camera.updateProjectionMatrix();
      };
      this.ro = new ResizeObserver(resize);
      this.ro.observe(cont);
    }

    /* ---------- model loading ---------- */
    loadModelBuffer(buf, name) {
      this.ensureGLTF().then(() => {
        const ext = name.split('.').pop().toLowerCase();
        const loader = new THREE.GLTFLoader();
        const onLoad = (gltf) => this.placeModel(gltf, name);
        const onErr = (e) => { console.warn('glb load error', e); this.note({ loadError: 'Failed to parse the model', modelName: '', loadingModel: false }); };
        try {
          if (ext === 'gltf') loader.parse(new TextDecoder().decode(buf), '', onLoad, onErr);
          else loader.parse(buf, '', onLoad, onErr);
        } catch (e) { onErr(e); }
      }).catch(() => this.note({ loadError: '3D loader blocked', modelName: '', loadingModel: false }));
    }

    placeModel(gltf, name) {
      const root = gltf.scene || gltf.scenes[0];
      if (!root) { this.note({ loadError: 'No scene in model', modelName: '' }); return; }

      // clear previous
      while (this.modelGroup.children.length) this.modelGroup.remove(this.modelGroup.children[0]);
      this.mouthMorphs = []; this.blinkMorphs = [];

      // fit & center
      const box = new THREE.Box3().setFromObject(root);
      const size = box.getSize(new THREE.Vector3());
      const center = box.getCenter(new THREE.Vector3());
      const maxDim = Math.max(size.x, size.y, size.z) || 1;
      const s = 2.7 / maxDim;
      root.position.sub(center);
      // robustness: many exported meshes have inverted winding / linear textures
      root.traverse(o => {
        if (o.isMesh && o.material) {
          const ms = Array.isArray(o.material) ? o.material : [o.material];
          ms.forEach(m => {
            m.side = THREE.DoubleSide;
            if (m.map) m.map.encoding = THREE.sRGBEncoding;
            m.needsUpdate = true;
          });
          o.frustumCulled = false;
        }
      });
      this.modelGroup.add(root);
      this.modelGroup.scale.setScalar(s);
      this.modelGroup.position.set(0, 0, 0);
      this.modelBaseScale = s;

      // pick the highest-poly mesh as the primary (for vertex-blend lip-sync)
      let best = null, bestN = -1;
      root.traverse(o => {
        if (o.isMesh && o.geometry && o.geometry.attributes.position) {
          const n = o.geometry.attributes.position.count;
          if (n > bestN) { bestN = n; best = o; }
        }
      });
      this.primaryMesh = best;
      this.blendActive = false;
      this.openPositions = best ? new Float32Array(best.geometry.attributes.position.array) : null;

      // collect morph targets
      const mouthRe = /(mouth.*open|jaw.?open|mouthopen|jawopen|viseme|lipsync|mbp|\baa\b|\bah\b|\boh\b)/i;
      const blinkRe = /(blink|eyeclos|eye_close|eyesclosed|eye.?blink)/i;
      root.traverse(o => {
        if (o.isMesh && o.morphTargetDictionary && o.morphTargetInfluences) {
          for (const keyRaw in o.morphTargetDictionary) {
            const idx = o.morphTargetDictionary[keyRaw];
            const key = keyRaw.toLowerCase();
            if (mouthRe.test(key)) this.mouthMorphs.push({ mesh: o, idx, w: /open|aa|jaw/.test(key) ? 1 : 0.6 });
            else if (blinkRe.test(key)) this.blinkMorphs.push({ mesh: o, idx });
          }
        }
      });
      // fallback: any morph mentioning mouth / open / jaw
      if (!this.mouthMorphs.length) {
        root.traverse(o => {
          if (o.isMesh && o.morphTargetDictionary) {
            for (const keyRaw in o.morphTargetDictionary) {
              const key = keyRaw.toLowerCase();
              if (key.includes('mouth') || key.includes('jaw') || key.includes('open'))
                this.mouthMorphs.push({ mesh: o, idx: o.morphTargetDictionary[keyRaw], w: 1 });
            }
          }
        });
      }

      // baked animations (idle, etc.)
      if (this.mixer) this.mixer.stopAllAction();
      this.mixer = null;
      if (gltf.animations && gltf.animations.length) {
        this.mixer = new THREE.AnimationMixer(root);
        gltf.animations.forEach(clip => this.mixer.clipAction(clip).play());
      }

      this.modelLoaded = true;
      this.note({ loadingModel: false });

      this.proceduralJaw = false;
      if (this.mouthMorphs.length) {
        this.note({ blendStatus: '', blendError: '' });
      } else if (!this.blendActive) {
        this.computeJaw();
      }
      this.note({ modelName: name, loadError: '' });
    }

    // Detect whether the model's mouth is CLOSED (→ open it on speech) or OPEN (→ close it at rest
    // and open toward the sculpted pose on speech), then build the lower-jaw vertex group + hinge.
    computeJaw() {
      const mesh = this.primaryMesh;
      if (!mesh || !this.openPositions) { this.proceduralJaw = false; return; }
      if (this.tongue && this.tongue.parent) { this.tongue.parent.remove(this.tongue); this.tongue = null; }
      const arr = this.openPositions, count = arr.length / 3;
      let xMin = Infinity, xMax = -Infinity, yMin = Infinity, yMax = -Infinity, zMin = Infinity, zMax = -Infinity;
      for (let i = 0; i < count; i++) {
        const x = arr[3 * i], y = arr[3 * i + 1], z = arr[3 * i + 2];
        if (x < xMin) xMin = x; if (x > xMax) xMax = x;
        if (y < yMin) yMin = y; if (y > yMax) yMax = y;
        if (z < zMin) zMin = z; if (z > zMax) zMax = z;
      }
      const H = (yMax - yMin) || 1, D = (zMax - zMin) || 1, W = (xMax - xMin) || 1, cx = (xMin + xMax) / 2;
      const P = this.jawParams;
      const smooth = (e0, e1, x) => { let t = (x - e0) / (e1 - e0); t = t < 0 ? 0 : t > 1 ? 1 : t; return t * t * (3 - 2 * t); };
      // nose tip = most forward point along the vertical centerline
      const B = 48, prof = new Float32Array(B).fill(-Infinity);
      for (let i = 0; i < count; i++) {
        const x = arr[3 * i], y = arr[3 * i + 1], z = arr[3 * i + 2];
        if (Math.abs(x - cx) / (0.5 * W) < 0.16) { const bi = Math.max(0, Math.min(B - 1, Math.floor((y - yMin) / H * B))); if (z > prof[bi]) prof[bi] = z; }
      }
      let noseZ = -Infinity, noseF = 0.45;
      for (let bi = Math.floor(B * 0.2); bi < Math.floor(B * 0.78); bi++) { if (prof[bi] > noseZ) { noseZ = prof[bi]; noseF = (bi + 0.5) / B; } }

      // mode: auto-detect by the share of recessed (interior/cavity) verts in the mouth band
      let mode = this.opts.mouthMode || 'auto';
      if (mode === 'auto') {
        const yLo = yMin + H * (noseF - 0.17), yHi = yMin + H * (noseF - 0.02);
        let lipZ = -Infinity, inBand = 0;
        for (let i = 0; i < count; i++) {
          const x = arr[3 * i], y = arr[3 * i + 1], z = arr[3 * i + 2];
          if (y >= yLo && y < yHi && Math.abs(x - cx) / (0.5 * W) < 0.18) { inBand++; if (z > lipZ) lipZ = z; }
        }
        const thr = lipZ - D * 0.13; let recessed = 0;
        for (let i = 0; i < count; i++) {
          const x = arr[3 * i], y = arr[3 * i + 1], z = arr[3 * i + 2];
          if (y >= yLo && y < yHi && Math.abs(x - cx) / (0.5 * W) < 0.18 && z < thr) recessed++;
        }
        const ratio = inBand ? recessed / inBand : 0;
        this._mouthOpenRatio = +ratio.toFixed(3);
        mode = ratio > 0.22 ? 'open' : 'closed';
      } else {
        mode = (mode === 'close-at-rest') ? 'open' : 'closed';
      }

      const idx = [], wts = [];
      if (mode === 'closed') {
        // CLOSED-MOUTH SOURCE → jaw hinges DOWN to open on speech (rests closed). Upper lip fixed.
        const mouthLine = noseF - P.mouthBelowNose;
        const Hy = yMin + H * (noseF + P.hingeAboveNose), Hz = zMin + D * P.hingeZ;
        for (let i = 0; i < count; i++) {
          const fy = (arr[3 * i + 1] - yMin) / H, fz = (arr[3 * i + 2] - zMin) / D;
          const wy = 1 - smooth(mouthLine - P.feather, mouthLine, fy);
          if (wy <= 0.001) continue;
          const wz = smooth(P.frontStart, P.frontEnd, fz);
          const w = wy * wz;
          if (w > 0.02) { idx.push(i); wts.push(w); }
        }
        if (idx.length < count * 0.002 || idx.length > count * 0.85) { this.proceduralJaw = false; return; }
        this.jawHinge = { y: Hy, z: Hz }; this.jawMode = 'open'; this.jawTravel = null;
        const mouthBi = Math.max(0, Math.min(B - 1, Math.floor(mouthLine * B)));
        let mfz = prof[mouthBi]; if (!isFinite(mfz)) mfz = zMin + D * 0.8;
        this.buildCavity(cx, yMin + H * mouthLine, mfz, W, H, D);
        this._smileGeom = { cx: cx, W: W, H: H, D: D, yMin: yMin, zMin: zMin, fyC: mouthLine };
        this.note({ blendStatus: 'closed-mouth model · jaw opens on speech', blendError: '' });
      } else {
        // OPEN-MOUTH SOURCE → upper lip anchored; lower jaw rotates UP to seal the lips, tongue /
        // lower interior travels rigidly with it (keeps its shape, no shear).
        const upperBotF = noseF - P.openMouthBelowNose;     // upper-lip bottom: at/above is FIXED
        const lowerTopF = noseF - P.lowerLipBelowNose;      // lower-lip top (bottom of the opening)
        const midF = (upperBotF + lowerTopF) / 2;           // opening middle — interior split
        const Hy = yMin + H * (noseF + P.closeHingeAboveNose), Hz = zMin + D * P.closeHingeZ;
        // lip-plane depth (front) so we can flag interior (tongue/teeth/throat) verts
        let lipZ = -Infinity; const yl = yMin + H * (noseF - 0.15), yh = yMin + H * (noseF - 0.02);
        for (let i = 0; i < count; i++) {
          const x = arr[3 * i], y = arr[3 * i + 1], z = arr[3 * i + 2];
          if (y >= yl && y < yh && Math.abs(x - cx) / (0.5 * W) < 0.2 && z > lipZ) lipZ = z;
        }
        const interiorThr = lipZ - D * 0.10;
        // Per-head chin share (head.json mouth.chin, 0..1; absent = 1 = the whole lower jaw turns as
        // one piece, unchanged for every head without it). Below the lower lip the motion fades to
        // this share, so a head with a rigid chin plate closes with its lips and keeps its jawline.
        const chin = this.opts.jawChin != null ? this.opts.jawChin : 1;
        const lipLo = lowerTopF - P.chinLipDepth;
        for (let i = 0; i < count; i++) {
          const x = arr[3 * i], y = arr[3 * i + 1], z = arr[3 * i + 2];
          const fx = Math.abs(x - cx) / (0.5 * W), fy = (y - yMin) / H, fz = (z - zMin) / D;
          // lower interior (tongue + lower teeth) rides with the jaw; upper interior (roof) stays
          const wInt = fy < midF ? 1 : (1 - smooth(midF, midF + 0.035, fy));
          // surface: upper lip fixed (above lowerTopF), lower lip + jaw lift; confined to the
          // central mouth/chin so the rigid cheek panels never move.
          const feather = 0.03 + smooth(0.16, 0.50, fx) * 0.20;
          const wx = 1 - smooth(0.26, 0.46, fx);          // motion gone before the cheek panels
          const wzf = 0.4 + 0.6 * smooth(0.34, 0.66, fz);  // front (lips/chin) leads, sides trail
          const wSurf = (1 - smooth(lowerTopF - feather, lowerTopF, fy)) * wx * wzf;
          // CORNER-CRACK FIX: interior vs surface used to be four HARD cut-offs (z < interiorThr,
          // fy > lowerTopF-0.06, fy < midF+0.02, fx < 0.22). Two neighbouring vertices either side
          // of a cut got weights ~1 vs ~0, so closing the jaw tore their triangle open: the crack
          // at the mouth corners (fx 0.22) and along the lip depth line, ~2% of the head height.
          // Each cut is now a smooth ramp centred on the same edge; the membership m blends the
          // two weights, so neighbours always move together (worst stretch ~20 -> ~2 per mille).
          const m = (1 - smooth(interiorThr - D * 0.08, interiorThr + D * 0.08, z))
                  * (1 - smooth(0.14, 0.30, fx))
                  * smooth(lowerTopF - 0.08, lowerTopF - 0.04, fy)
                  * (1 - smooth(midF, midF + 0.04, fy));
          const keep = chin >= 1 ? 1 : chin + (1 - chin) * smooth(lipLo - P.chinFeather, lipLo, fy);
          const w = (wSurf + (wInt - wSurf) * m) * keep;
          if (w > 0.005) { idx.push(i); wts.push(w); }
        }
        if (idx.length < count * 0.002 || idx.length > count * 0.92) { this.proceduralJaw = false; return; }
        this.jawHinge = { y: Hy, z: Hz }; this.jawMode = 'close'; this.jawTravel = P.closeRest;
        if (this.cavity && this.cavity.parent) this.cavity.parent.remove(this.cavity);
        this.cavity = null; // interior glow is in front of any backing shell — a cavity wouldn't help
        this.mouthAnchor = { x: cx, y: yMin + H * midF, z: lipZ, w: W, h: H, d: D };
        this._smileGeom = { cx: cx, W: W, H: H, D: D, yMin: yMin, zMin: zMin, fyC: midF };
        this.buildTongue(this.mouthAnchor);
        this.note({ blendStatus: 'open-mouth model · closes at rest, opens on speech', blendError: '' });
      }
      this.jawIdx = new Int32Array(idx);
      this.jawW = new Float32Array(wts);
      this.lastJawAngle = -999;
      this.computeSmile();
      this.proceduralJaw = true;
    }

    // Closed-mouth SMILE, shown in the 'finished' phase: both mouth corners lift along a smooth
    // Gaussian field (no hard edges, so it cannot tear the mesh). Precomputed once per head;
    // animate() blends it in by smileAmt. Strength per head: head.json "mouth": {"smile": 0..2}.
    computeSmile() {
      const g = this._smileGeom, arr = this.openPositions;
      this.smileIdx = null; this.smileDelta = null; this.smileAt = null; this.smileOnly = null;
      this.lastSmile = -1;
      const S = this.opts.smileStrength != null ? this.opts.smileStrength : 1;
      if (!g || !arr || !(S > 0)) return;
      const smooth = (e0, e1, x) => { let t = (x - e0) / (e1 - e0); t = t < 0 ? 0 : t > 1 ? 1 : t; return t * t * (3 - 2 * t); };
      const count = arr.length / 3, FXC = 0.24, SX = 0.09, SY = 0.05;
      const idx = [], d = [];
      for (let i = 0; i < count; i++) {
        const x = arr[3 * i], y = arr[3 * i + 1], z = arr[3 * i + 2];
        const ex = (Math.abs(x - g.cx) / (0.5 * g.W) - FXC) / SX, ey = ((y - g.yMin) / g.H - g.fyC) / SY;
        const q = ex * ex + ey * ey;
        if (q > 9) continue;                                   // beyond 3 sigma
        const s = Math.exp(-0.5 * q) * smooth(0.45, 0.75, (z - g.zMin) / g.D) * S;   // front face only
        if (s < 0.01) continue;
        idx.push(i);
        d.push(Math.sign(x - g.cx) * 0.012 * g.W * s, 0.035 * g.H * s, -0.010 * g.D * s);
      }
      if (!idx.length) return;
      this.smileIdx = new Int32Array(idx);
      this.smileDelta = new Float32Array(d);
      this.smileAt = new Int32Array(count).fill(-1);
      for (let k = 0; k < idx.length; k++) this.smileAt[idx[k]] = k;
      const inJaw = new Uint8Array(count);
      if (this.jawIdx) for (let k = 0; k < this.jawIdx.length; k++) inJaw[this.jawIdx[k]] = 1;
      this.smileOnly = new Int32Array(idx.filter(i => !inJaw[i]));
    }

    // Procedural tongue: a soft tapered form seated in the mouth cavity (child of the face mesh so
    // it travels with the head). Hidden behind the lips when sealed, revealed as they part.
    buildTongue(a) {
      if (this.tongue && this.tongue.parent) this.tongue.parent.remove(this.tongue);
      this.tongue = null;
      if (!this.primaryMesh || !a || this.opts.showTongue === false) return;
      const geo = new THREE.SphereGeometry(1, 32, 22);
      const p = geo.attributes.position;
      for (let i = 0; i < p.count; i++) {               // taper toward the tip (+z), flatten on top
        let x = p.getX(i), y = p.getY(i), z = p.getZ(i);
        const front = Math.max(0, z);                   // 0..1 toward the tip
        const taper = 1 - 0.45 * front;                 // narrower at the tip
        x *= taper; y *= (1 - 0.25 * front) * (y > 0 ? 0.85 : 1); // slightly flatter top
        p.setXYZ(i, x, y, z);
      }
      geo.computeVertexNormals();
      const col = new THREE.Color(this.opts.tongueColor || '#bf5566');
      const mat = new THREE.MeshStandardMaterial({ color: col, roughness: 0.5, metalness: 0.05,
        emissive: col.clone().multiplyScalar(0.22) });
      const t = new THREE.Mesh(geo, mat);
      t.scale.set(a.w * 0.058, a.h * 0.034, a.d * 0.072);  // compact; sits inside the mouth
      t.position.set(a.x, a.y - a.h * 0.05, a.z - a.d * 0.23); // recessed behind the lips → never protrudes
      t.rotation.x = -0.24;                             // tip dips down toward the lower lip
      t.renderOrder = 0;
      this.primaryMesh.add(t);
      this.tongue = t;
      this.tongueBase = { y: t.position.y, z: t.position.z };
    }

    // Dark interior: a slightly shrunk, undeformed copy of the head just inside the outer shell.
    // Any real opening — the mouth when the jaw drops — reveals it as darkness.
    buildCavity(cx, mouthY, frontZ, W, H, D) {
      if (this.cavity && this.cavity.parent) this.cavity.parent.remove(this.cavity);
      if (!this.primaryMesh) return;
      const geo = this.primaryMesh.geometry;
      geo.computeBoundingBox();
      const ctr = new THREE.Vector3(); geo.boundingBox.getCenter(ctr);
      const s = this.jawParams.innerScale;
      const cloneGeo = geo.clone();
      if (this.openPositions && cloneGeo.attributes.position.array.length === this.openPositions.length) {
        cloneGeo.attributes.position.array.set(this.openPositions); // always the pristine closed pose
        cloneGeo.attributes.position.needsUpdate = true;
      }
      const inner = new THREE.Mesh(cloneGeo, new THREE.MeshBasicMaterial({ color: 0x05070c }));
      inner.scale.setScalar(s);
      inner.position.copy(ctr).multiplyScalar(1 - s); // scale about the head center
      inner.frustumCulled = false;
      inner.renderOrder = -1;
      this.primaryMesh.add(inner);
      this.cavity = inner;
    }

    // ---- dedicated "sleeping" mesh (swapped in for the long_idle/sleeping status) ----
    loadSleepBuffer(buf, name) {
      this.ensureGLTF().then(() => {
        const ext = (name || '').split('.').pop().toLowerCase();
        const loader = new THREE.GLTFLoader();
        const onLoad = (gltf) => this.placeSleepModel(gltf, name);
        const onErr = (e) => { console.warn('sleep glb error', e); this.note({ sleepName: 'Failed to parse' }); };
        try { if (ext === 'gltf') loader.parse(new TextDecoder().decode(buf), '', onLoad, onErr); else loader.parse(buf, '', onLoad, onErr); }
        catch (e) { onErr(e); }
      }).catch(() => this.note({ sleepName: '3D loader blocked' }));
    }
    placeSleepModel(gltf, name) {
      const root = gltf.scene || gltf.scenes[0];
      if (!root) { this.note({ sleepName: 'No scene in model' }); return; }
      while (this.sleepGroup.children.length) this.sleepGroup.remove(this.sleepGroup.children[0]);
      const box = new THREE.Box3().setFromObject(root);
      const size = box.getSize(new THREE.Vector3());
      const center = box.getCenter(new THREE.Vector3());
      const maxDim = Math.max(size.x, size.y, size.z) || 1;
      const s = 2.7 / maxDim;
      root.position.sub(center);
      root.traverse(o => {
        if (o.isMesh && o.material) {
          const ms = Array.isArray(o.material) ? o.material : [o.material];
          ms.forEach(m => { m.side = THREE.DoubleSide; if (m.map) m.map.encoding = THREE.sRGBEncoding; m.needsUpdate = true; });
          o.frustumCulled = false;
        }
      });
      this.sleepGroup.add(root);
      this.sleepGroup.scale.setScalar(s);
      this.sleepGroup.position.set(0, 0, 0);
      this.sleepLoaded = true;
      this.note({ sleepName: name });
    }

    /* ---------- speech / animation ---------- */
    speechAmp(tt) {
      const gate = Math.sin(tt * 3.0) > -0.35 ? 1 : 0.1;
      let a = (0.5 + 0.5 * Math.sin(tt * 20)) * (0.45 + 0.55 * Math.sin(tt * 7.7 + 1));
      return Math.max(0, a) * gate;
    }

    animate() {
      this.raf = requestAnimationFrame(() => this.animate());
      if (!this.renderer) return;
      const t = this.clock.getElapsedTime();
      const dt = Math.min(0.05, t - this.lastT); this.lastT = t;
      const phase = this.phase;

      if (t > this.nextBlink) { this.blinkStart = t; this.nextBlink = t + 2 + Math.random() * 3.2; }
      let blink = 1;
      const since = t - this.blinkStart;
      if (since < 0.16) blink = 1 - Math.sin((since / 0.16) * Math.PI) * 0.93;

      let amp = 0;
      if (phase === 'talking') {
        // Prefer the REAL audio envelope (posted by the parent from this lane's analyser) so the
        // mouth follows the actual speech; fall back to the procedural curve only when no envelope
        // is arriving (browser-TTS path, or the analyser is unavailable). ~0.22s freshness window
        // tolerates a dropped rAF post without ever letting the mouth freeze mid-word.
        const envFresh = (t - this.extMouthAt) < 0.22;
        amp = envFresh ? this.extMouth : this.speechAmp(t - this.speakStart);
      }

      // normalized mouth (0..1) for morph targets
      let mnTarget = 0;
      if (phase === 'talking') mnTarget = Math.min(1, amp * 1.12);
      this.mouthOpenNorm += (mnTarget - this.mouthOpenNorm) * 0.45;
      const smileTarget = (phase === 'finished' && this.smileIdx) ? 1 : 0;
      this.smileAmt = (this.smileAmt || 0) + (smileTarget - (this.smileAmt || 0)) * 0.06;
      if (!smileTarget && this.smileAmt < 0.002) this.smileAmt = 0;

      if (this.mixer) this.mixer.update(dt);

      // The real head is the ONLY render path now — there is no placeholder-ball branch.
      if (this.modelLoaded) {
        const v = this.mouthOpenNorm;
        this.mouthMorphs.forEach(m => { m.mesh.morphTargetInfluences[m.idx] = Math.min(1, v * m.w); });
        this.blinkMorphs.forEach(m => { m.mesh.morphTargetInfluences[m.idx] = 1 - blink; });
        // two-pose vertex blend (closed <-> open) for rigless lip-sync
        if (this.blendActive && Math.abs(v - this.lastBlendV) > 0.004) {
          this.lastBlendV = v;
          const arr = this.blendAttr.array, op = this.openPositions, cl = this.closedPositions, n = arr.length;
          for (let i = 0; i < n; i++) arr[i] = cl[i] + (op[i] - cl[i]) * v;
          this.blendAttr.needsUpdate = true;
        }
        // procedural jaw: closed-source opens DOWN on speech; open-source closes UP at rest
        if (this.proceduralJaw && !this.blendActive) {
          const vv = Math.max(0, Math.min(1, v));
          let theta;
          if (this.jawMode === 'close') {
            const rest = (this.opts.jawCloseScale != null ? this.opts.jawCloseScale : 1) * (this.jawTravel != null ? this.jawTravel : this.jawParams.closeRest);
            theta = -rest * (1 - vv);   // up-rotation closes the lips at rest; relaxes toward open on speech
          } else {
            const openMax = this.opts.jawStrength != null ? this.opts.jawStrength : this.jawParams.openMax;
            theta = openMax * vv;       // down-rotation opens the mouth on speech
          }
          const sm = this.smileAmt || 0;
          if (Math.abs(theta - this.lastJawAngle) > 0.0015 || Math.abs(sm - (this.lastSmile || 0)) > 0.003
              || (sm === 0 && this.lastSmile > 0)) {
            this.lastJawAngle = theta;
            this.lastSmile = sm;
            const sAt = this.smileAt, sd = this.smileDelta;
            const pos = this.primaryMesh.geometry.attributes.position;
            const arr = pos.array, base = this.openPositions, Hy = this.jawHinge.y, Hz = this.jawHinge.z;
            const ca = Math.cos(theta), sa = Math.sin(theta);
            const idxs = this.jawIdx, ws = this.jawW, m = idxs.length;
            for (let k = 0; k < m; k++) {
              const i = idxs[k], w = ws[k], b = i * 3;
              const by = base[b + 1], bz = base[b + 2];
              const dy = by - Hy, dz = bz - Hz;
              const ry = Hy + (dy * ca - dz * sa);
              const rz = Hz + (dy * sa + dz * ca);
              arr[b + 1] = by + (ry - by) * w;
              arr[b + 2] = bz + (rz - bz) * w;
              const s3 = sAt ? sAt[i] * 3 : -3;
              if (s3 >= 0) {
                arr[b] = base[b] + sd[s3] * sm; arr[b + 1] += sd[s3 + 1] * sm; arr[b + 2] += sd[s3 + 2] * sm;
              }
            }
            if (this.smileOnly) {                      // corner verts the jaw never moves
              const so = this.smileOnly;
              for (let k = 0; k < so.length; k++) {
                const i = so[k], b = i * 3, s3 = sAt[i] * 3;
                arr[b] = base[b] + sd[s3] * sm;
                arr[b + 1] = base[b + 1] + sd[s3 + 1] * sm;
                arr[b + 2] = base[b + 2] + sd[s3 + 2] * sm;
              }
            }
            pos.needsUpdate = true;
          }
          if (this.tongue && this.jawMode === 'close' && this.mouthAnchor) {
            const a = this.mouthAnchor, op = vv;        // 0 = lips sealed, 1 = native open pose
            this.tongue.visible = this.opts.showTongue !== false; // backs the opening → hides the baked interior
            this.tongue.position.y = this.tongueBase.y + op * a.h * 0.012; // rides up a touch as it opens
            this.tongue.position.z = this.tongueBase.z + op * a.d * 0.012; // small forward shift, stays inside
          }
        }
      }

      // ---- per-status head motion + lighting ----
      let rx = 0, ry = 0, rz = 0, eyeUp = 0, browT = 0;
      let bobAmp = 0.03, bobFreq = 1.4, breathFreq = 1.4, breathAmp = 0.006;
      let lightMul = 1, tint = this.opts.accentColor || '#7aa2ff';
      switch (phase) {
        case 'talking':
          rx = -amp * 0.06; ry = Math.sin(t * 0.45) * 0.05; browT = amp * 0.05;
          lightMul = 1.05; tint = '#9fe6c0'; break;
        case 'listening':
          rx = 0.12; ry = Math.sin(t * 0.5) * 0.05; browT = 0.03;
          lightMul = 1 + 0.18 * Math.sin(t * 3); break;
        case 'thinking':
          rz = 0.14; rx = -0.06; ry = 0.12 + Math.sin(t * 0.6) * 0.05; eyeUp = 0.05; browT = -0.025;
          lightMul = 0.9 + 0.15 * Math.sin(t * 1.6); tint = '#e0a85c'; break;
        case 'working':
          ry = Math.sin(t * 2.2) * 0.17; rx = Math.sin(t * 4.4) * 0.025;
          bobAmp = 0.018; bobFreq = 4.4; lightMul = 1.05 + 0.22 * Math.sin(t * 5); tint = '#4cc4e0'; break;
        case 'waiting':
          ry = Math.sin(t * 0.28) * 0.09; rz = Math.sin(t * 0.4) * 0.05; rx = 0.02;
          breathFreq = 1.0; bobAmp = 0.022; lightMul = 0.82; tint = '#9aa5bb'; break;
        case 'sleeping':
          rx = 0.22 + Math.sin(t * 0.6) * 0.05; ry = Math.sin(t * 0.3) * 0.03;
          breathFreq = 0.7; breathAmp = 0.014; bobAmp = 0.05; bobFreq = 0.7;
          lightMul = 0.45; tint = '#5b6680'; break;
        case 'finished':
          rx = -0.1 + Math.sin(t * 1.2) * 0.02; ry = Math.sin(t * 0.5) * 0.04;
          lightMul = 1.3; tint = '#46d27f'; break;
        case 'error':
          ry = Math.sin(t * 9) * 0.1; rx = 0.05;
          lightMul = 0.7 + 0.3 * (0.5 + 0.5 * Math.sin(t * 12)); tint = '#e0655f'; break;
        default:
          ry = Math.sin(t * 0.4) * 0.1; break;
      }
      this.eyeLook += (eyeUp - this.eyeLook) * 0.1;
      this.browRaise += (browT - this.browRaise) * 0.12;

      const ag = this.modelGroup;
      const rk = this.modelLoaded ? 0.6 : 1;
      ag.rotation.x += (rx * rk - ag.rotation.x) * 0.08;
      ag.rotation.y += (ry * rk - ag.rotation.y) * 0.06;
      ag.rotation.z += (rz * rk - ag.rotation.z) * 0.08;
      ag.position.y = Math.sin(t * bobFreq) * bobAmp;
      if (this.accentLight) {
        if (!this._tintCol) this._tintCol = new THREE.Color();
        this._tintCol.set(tint);
        this.accentLight.color.lerp(this._tintCol, 0.08);
        this.accentLight.intensity += (1.1 * lightMul - this.accentLight.intensity) * 0.1;
      }

      let rScale = 1, rEmis = 0.45;
      if (phase === 'listening') { rScale = 1 + 0.035 * Math.sin(t * 3); rEmis = 0.6 + 0.3 * Math.sin(t * 3); }
      else if (phase === 'thinking') { this.ring.rotation.z += 0.035; rEmis = 0.7; }
      else if (phase === 'talking') { rScale = 1 + amp * 0.06; rEmis = 0.5 + amp * 0.8; }
      else rEmis = 0.4 + 0.06 * Math.sin(t * 1.5);
      this.ring.scale.set(rScale, rScale, 1);
      this.ring.material.emissiveIntensity = rEmis;

      // swap to the dedicated sleeping mesh when one is loaded
      const sleepingNow = phase === 'sleeping' && this.sleepLoaded;
      if (this.sleepGroup) {
        this.sleepGroup.visible = sleepingNow;
        if (sleepingNow) {
          this.sleepGroup.rotation.y = Math.sin(t * 0.3) * 0.04;
          this.sleepGroup.position.y = Math.sin(t * 0.7) * 0.02;
        }
      }
      if (this.modelGroup && this.modelLoaded) this.modelGroup.visible = !sleepingNow;

      this.renderer.render(this.scene, this.camera);
    }

    /* ---------- phase machine (parent-driven; no demo auto-cycle) ---------- */
    setPhase(p) {
      if (p === 'long_idle') p = 'sleeping';   // long idle → the dedicated sleeping mesh
      // NaN guard: stamp speakStart on ENTRY to talking so speechAmp(t - speakStart) is finite.
      // Without it the mouth morph influence goes NaN and collapses the loaded face (the export's
      // speakStart-blank-head bug). Stamp only on transition so re-posts don't reset the animation.
      if (p === 'talking' && this.phase !== 'talking' && this.clock && typeof this.clock.getElapsedTime === 'function') {
        this.speakStart = this.clock.getElapsedTime();
      }
      this.phase = p;
    }

    /* ---------- patch #3: head auto-load (?head= + head.json + ~5-min retry + deferred sleeping) ---------- */
    autoload() {
      const self = this;
      const who = new URLSearchParams(location.search).get('head') || 'lumencore';
      this.headSlug = who;              // which head THIS frame loads (per-frame determinism probe)
      const base = headsBase() + who + '/';
      let done = false, loading = false, n = 0;
      const clean = (v, fb) => { v = String(v || '').trim(); return (!v || v.indexOf('/') >= 0 || v.indexOf('\\') >= 0 || v.indexOf('..') >= 0) ? (fb || '') : v; };
      const buf = (u) => fetch(u).then(r => { if (!r.ok) throw new Error(u + ' ' + r.status); return r.arrayBuffer(); });
      function attempt() {
        if (done || loading) return;
        loading = true;
        fetch(base + 'head.json', { cache: 'no-store' }).then(r => r.ok ? r.json() : {}).catch(() => ({}))
          .then(cfg => {
            cfg = cfg || {};
            const model = clean(cfg.model, 'model.glb'), sleeping = clean(cfg.sleeping, 'sleeping.glb');
            // Optional per-head mouth tuning — head.json "mouth": {"close": 0..2}, how far the jaw
            // closes at rest (the heads are sculpted with different openings). Absent, null, a
            // non-number or out of range keeps the shared default, so a head without it is unchanged.
            const mc = cfg.mouth && typeof cfg.mouth === 'object' ? cfg.mouth.close : undefined;
            if (typeof mc === 'number' && isFinite(mc) && mc >= 0 && mc <= 2) {
              self.opts = Object.assign({}, self.opts, { jawCloseScale: mc });
            }
            const ms = cfg.mouth && typeof cfg.mouth === 'object' ? cfg.mouth.smile : undefined;
            if (typeof ms === 'number' && isFinite(ms) && ms >= 0 && ms <= 2) {
              self.opts = Object.assign({}, self.opts, { smileStrength: ms });
            }
            // head.json "mouth": {"chin": 0..1} — how much of the jaw's closing motion reaches the
            // chin (1 = all of it, the default). 0 keeps the chin and jawline as sculpted and closes
            // the mouth with the lower lip alone.
            const mch = cfg.mouth && typeof cfg.mouth === 'object' ? cfg.mouth.chin : undefined;
            if (typeof mch === 'number' && isFinite(mch) && mch >= 0 && mch <= 1) {
              self.opts = Object.assign({}, self.opts, { jawChin: mch });
            }
            // encode the file name: a '#', '?' or '%' in it must not cut the URL short (GCG-05)
            return buf(base + encodeURIComponent(model)).then(b => {
              self.loadModelBuffer(b, model);
              done = true;                               // model fetched + load kicked off → stop retrying
              if (sleeping) self._deferSleeping(base + encodeURIComponent(sleeping), sleeping);
            });
          })
          .catch(e => { console.warn('[autoload] retry', e); loading = false; });   // transient → a later tick retries
      }
      attempt();
      // Keep retrying for ~5min: while a crew runs the server can starve a 40MB GLB fetch; a failed
      // attempt self-heals instead of leaving the lane empty until a manual reload.
      const t = setInterval(() => { if (done || ++n > 1200) { clearInterval(t); return; } attempt(); }, 250);
    }
    // Defer the SLEEPING mesh until the main head is applied (another 40-55MB download+parse that
    // otherwise competes with first paint; long_idle needs it minutes later). 5-min failsafe.
    _deferSleeping(url, name) {
      const self = this; let k = 0;
      const h = setInterval(() => {
        if (!(self.modelLoaded || ++k > 600)) return;
        clearInterval(h);
        fetch(url).then(r => { if (!r.ok) throw new Error(url + ' ' + r.status); return r.arrayBuffer(); })
          .then(b => self.loadSleepBuffer(b, name))
          .catch(e => console.warn('[autoload] sleeping skipped', e));
      }, 500);
    }

    /* ---------- patch #4: parent phase bridge (postMessage holo-phase → setPhase) ----------
       plus the real-audio mouth bridge (holo-mouth): the parent posts this lane's live TTS RMS
       envelope at ~rAF cadence; we map it to a 0..1 mouth-open and stamp the time so animate()
       drives the mouth from the ACTUAL speech (falling back to speechAmp() when it goes stale). */
    installPhaseBridge() {
      const self = this;
      // Neural speech RMS (measured): pauses ~0, speech ~0.09..0.33, peaks ~0.47. Gain 4.0 maps a
      // normal-volume syllable to a near-full open and leaves the pauses closed; clamp caps loud peaks.
      const ENV_GAIN = 4.0;
      window.addEventListener('message', ev => {
        const d = ev && ev.data;
        if (!d) return;
        if (d.type === 'holo-mouth') {
          let rms = +d.rms;
          if (!isFinite(rms) || rms < 0) rms = 0;
          let v = rms * ENV_GAIN;
          self.extMouth = v > 1 ? 1 : v;
          self.extMouthAt = self.clock ? self.clock.getElapsedTime() : 0;
          return;
        }
        if (d.type !== 'holo-phase') return;
        self.setPhase(String(d.phase || 'idle'));
      });
    }
  }

  function boot() {
    const canvas = document.getElementById('view');
    const container = document.getElementById('stage');
    const av = new Avatar(canvas, container);
    window.__ariaComp = av;          // the global the /talk app + verify scripts read
    av.initThree();
    av.animate();
    av.installPhaseBridge();
    av.autoload();
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
})();
