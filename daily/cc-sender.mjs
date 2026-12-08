import {pathToFileURL} from 'node:url';

export async function claudeSender(require) {
  const {query,createSdkMcpServer,tool}=await import(pathToFileURL(require.resolve('@anthropic-ai/claude-agent-sdk')));
  const {z}=require('zod');
  function makeSendServer(send) {
    return createSdkMcpServer({name:'daily_pair',tools:[tool('send',
      '普通信只填 text。主动索证填 evidence（本次新 UUID，重试沿用），text 可按现象索取资料，或引用上封清单编号追取母片、时段和对照，登记后可结束回合。委托评审用 review，正式结论用 review_to。非紧急进度用交接笔记。工具成功后无需再写 ASTRA 信封。',
      {text:z.string(),review:z.boolean().optional(),review_to:z.string().uuid().optional(),
       evidence:z.string().uuid().optional().describe('索证请求的唯一编号'),
       for_review:z.string().uuid().optional().describe('索证所属原评审；当前共享评审自动关联'),
       summary:z.string().optional().describe('长评审的推荐、依据、保留意见；text 放完整共享原文')},async ({text,review,review_to,summary,evidence,for_review},extra)=>{
        try {
          if(typeof extra?.requestId!=='number' && typeof extra?.requestId!=='string')
            throw Error('工具请求缺少编号');
          const id=send(text,extra.requestId,review,review_to,summary,evidence,for_review);
          return {content:[{type:'text',text:'已登记 · '+id}]};
        } catch(error) {
          return {isError:true,content:[{type:'text',text:error.message}]};
        }
      })]});
  }
  return {query,makeSendServer};
}
