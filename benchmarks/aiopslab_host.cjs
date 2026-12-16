'use strict';

const fs = require('node:fs');
const path = require('node:path');
const readline = require('node:readline');

const input = readline.createInterface({input:process.stdin, crlfDelay:Infinity});
const iterator = input[Symbol.asyncIterator]();
function send(data) {
  process.stdout.write(JSON.stringify(data) + '\n');
}
async function receive() {
  const item = await iterator.next();
  if (item.done) throw Error('controller_pipe_closed');
  return JSON.parse(item.value);
}

async function main() {
  const {task, directory, timeoutMs, maxSteps, runtimeLock, kindConfig, loadImages, pythonPath} = await receive();
  const source = task.source;
  const providerPath = path.resolve(source, '../../adapters/aiopslab-provider.cjs');
  const Provider = require(providerPath);
  const synthetic = task.mode === 'worker';
  const config = {
    outputDir:directory, agent:'dsh', synthetic, fullSuite:!synthetic,
    pythonPath, workerPath:path.join(source,'worker.py'), mcpHost:'127.0.0.1',
    timeoutMs, prepareTimeoutMs:Math.max(600000,timeoutMs),
    maxSteps, kindConfigPath:kindConfig, loadImages,
    ...(synthetic ? {} : {
      runtimeLock, runtimeLockSha256:require('node:crypto').createHash('sha256').update(fs.readFileSync(runtimeLock)).digest('hex'),
    }),
  };
  const provider = new Provider({config,runAgent:async args => {
    await args.onReadyToSend({deadlineUnixMs:Date.now() + args.timeoutMs});
    send({event:'ready',url:args.url,token:args.token,prompt:args.prompt,tools:args.toolNames,
      namespace:args.namespace,timeout:args.timeoutMs / 1000});
    const response = await receive();
    if (response.event !== 'done') throw Error('controller_aborted');
    if (!Array.isArray(response.calls)) throw Error('missing_pi_trajectory');
    return {answer:'',trajectory:response.calls};
  }});
  const result = await provider.callApi('',{vars:{case_id:task.id}},{});
  send({event:'result',result});
  input.close();
}

main().catch(error => {
  send({event:'fatal',reason:String(error.message).slice(0,350)});
  input.close();
  process.exitCode = 1;
});
