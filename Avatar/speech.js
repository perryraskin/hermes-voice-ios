import { Processor } from './head/modules/processor.mjs'
import { Training } from './head/modules/training.mjs'
import { RECORD_LEN, RECORD_OFFSET } from './head/modules/parameters.mjs'
import bytes from './head/dist/model-en-mixed.bin'

const training = new Training()
const model = []
for (let i = 0; i < bytes.length; i += RECORD_OFFSET) {
  model.push(training.decodeBinaryRecord(new Float32Array(bytes.buffer, bytes.byteOffset+i, RECORD_LEN)))
}

// Half-width, half-height (thousandths of a head-space unit), visible teeth.
// HeadAudio model order: aa E I O U, PP SS TH DD FF, kk nn RR CH silence.
export const poses = [
  [36,26,0],[41,15,.6],[42,10,.8],[25,24,0],[19,16,0],
  [30,3,0],[36,7,1],[32,11,.9],[34,13,.7],[32,7,1],
  [34,17,.3],[33,9,.5],[26,14,.1],[27,10,.65],[30,3,0]
]
export function detector(rate, emit) {
  const processor = new Processor({sampleRate:rate}, {port:{postMessage(m) {
    if (m.event === 'viseme') emit(m.viseme)
    if (m.event === 'ended') emit(14)
  }}})
  processor._onmessage({data:{event:'model',model}})
  return samples => processor.process(samples)
}
