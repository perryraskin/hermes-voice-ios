import {createVisi} from './visi/src/core/state.ts'
import {mount} from './visi/src/core/render.ts'
import {detector,poses} from './speech.js'

const face = createVisi({figure:'sprout',restingMood:'warm',colours:{feelings:{warm:['#d3f0bf','#80c1a1','#317b72','#183e42']}}})
let activity, rate, processAudio, lastSound = 0, target = poses[14]
const current = [...target]
window.pose = () => {
  if (performance.now()-lastSound > 115) target = poses[14]
  for (let i=0;i<3;i++) current[i] += (target[i]-current[i]) * (target === poses[5] ? .85 : .52)
  return [current[0]/1000,current[1]/1000,current[2]]
}
window.updateFace = (state, volume, hz, pcm) => {
  if (activity !== state) {
    activity = state
    processAudio = null
    target = poses[14]
    current.splice(0,3,...target)
    face[state]()
  }
  if (state !== 'speak') return
  face.voice(Math.min(1,Math.max(0,volume)))
  if (!pcm) return
  if (!processAudio || rate !== hz) {
    rate = hz
    processAudio = detector(rate, id => {
      target = poses[id] || poses[14]
      lastSound = performance.now()
    })
  }
  const bytes = Uint8Array.from(atob(pcm), c => c.charCodeAt(0))
  processAudio(new Float32Array(bytes.buffer))
}
const canvas = document.querySelector('canvas')
canvas.addEventListener('webglcontextlost',()=>window.ready=false)
mount(canvas, face, {framing:'face'})
window.ready = true
