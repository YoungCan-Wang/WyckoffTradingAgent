'use strict'

/**
 * 账号切换后，进行中的旧 IPC 不得把上一用户结果写回已被 clear 的缓存。
 */
const test = require('node:test')
const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const { join } = require('node:path')

const SRC = readFileSync(
  join(__dirname, '..', 'src', 'renderer', 'lib', 'ipcCache.ts'),
  'utf8',
)

test('ipcCache generation 挡住换号后的陈旧写回', () => {
  assert.match(SRC, /let generation = 0/)
  assert.match(SRC, /export function ipcCacheGeneration/)
  assert.match(
    SRC,
    /expectedGeneration !== undefined && expectedGeneration !== generation/,
    'writeIpcCache 必须拒绝过期 generation',
  )
  assert.match(SRC, /generation \+= 1/, 'clearIpcCache 必须递增 generation')

  // 行为仿真：与 ipcCache.ts 同语义，确认 stale write 不会污染清空后的 store。
  const store = new Map()
  let generation = 0
  const write = (key, value, expectedGeneration) => {
    if (expectedGeneration !== undefined && expectedGeneration !== generation) return
    store.set(key, value)
  }
  const clear = () => {
    store.clear()
    generation += 1
  }

  const genAlice = generation
  write('approve_records:{}', { id: 'alice' }, genAlice)
  assert.equal(store.get('approve_records:{}').id, 'alice')

  clear()
  assert.equal(store.has('approve_records:{}'), false)
  write('approve_records:{}', { id: 'alice-stale' }, genAlice)
  assert.equal(store.has('approve_records:{}'), false, '旧 generation 写回必须丢弃')

  write('approve_records:{}', { id: 'bob' }, generation)
  assert.equal(store.get('approve_records:{}').id, 'bob')
})
