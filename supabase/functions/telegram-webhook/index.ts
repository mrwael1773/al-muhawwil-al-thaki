import { createClient } from "npm:@supabase/supabase-js@2";

const headers = { "content-type": "application/json; charset=utf-8" };
const json = (data: unknown, status = 200) =>
  new Response(JSON.stringify(data), { status, headers });

const PROJECT_URL = "https://wwwemnlyhwvpeltthcqn.supabase.co";
const WEBHOOK_URL = PROJECT_URL + "/functions/v1/telegram-webhook";

async function telegramCall(token: string, method: string, body: Record<string, unknown>) {
  const response = await fetch("https://api.telegram.org/bot" + token + "/" + method, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  });
  const result = await response.json().catch(() => ({}));
  if (!response.ok || result?.ok !== true) throw new Error("telegram_" + method + "_failed");
  return result;
}

function sameSecret(a: string, b: string): boolean {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

Deno.serve(async (req: Request) => {
  const url = new URL(req.url);

  if (req.method === "GET") {
    return json({
      ok: true,
      service: "telegram-webhook",
      botTokenConfigured: Boolean(Deno.env.get("BOT_TOKEN")),
      webhookSecretConfigured: Boolean(Deno.env.get("TELEGRAM_WEBHOOK_SECRET")),
      setup: "POST /register with x-webhook-setup-secret header",
    });
  }

  if (req.method !== "POST") return json({ error: "method_not_allowed" }, 405);

  const expected = Deno.env.get("TELEGRAM_WEBHOOK_SECRET");
  if (!expected) return json({ error: "webhook_secret_not_configured" }, 503);

  // Dashboard test panels call the function root URL, so accept the setup header there too.
  const isSetupRequest = url.pathname.endsWith("/register") || req.headers.has("x-webhook-setup-secret");
  if (isSetupRequest) {
    const suppliedSetup = req.headers.get("x-webhook-setup-secret") ?? "";
    if (!sameSecret(expected, suppliedSetup)) return json({ error: "unauthorized" }, 401);

    const botToken = Deno.env.get("BOT_TOKEN");
    if (!botToken) return json({ error: "bot_token_not_configured" }, 503);

    if (!/^[A-Za-z0-9_-]{1,256}$/.test(expected)) {
      return json({ error: "webhook_secret_format_invalid", hint: "Use only A-Z, a-z, 0-9, underscore, or hyphen." }, 400);
    }

    const telegramResponse = await fetch(`https://api.telegram.org/bot${botToken}/setWebhook`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        url: WEBHOOK_URL,
        secret_token: expected,
        allowed_updates: ["message", "callback_query"],
        drop_pending_updates: false
      })
    });

    const telegramResult = await telegramResponse.json().catch(() => ({}));
    if (!telegramResponse.ok || telegramResult.ok !== true) {
      console.error("telegram_set_webhook_failed", telegramResult.error_code ?? telegramResponse.status);
      return json({ ok: false, error: "telegram_registration_failed", telegramErrorCode: telegramResult.error_code ?? null }, 502);
    }

    const infoResponse = await fetch(`https://api.telegram.org/bot${botToken}/getWebhookInfo`);
    const info = await infoResponse.json().catch(() => ({}));
    return json({
      ok: true,
      registered: true,
      webhookUrlMatches: info?.result?.url === WEBHOOK_URL,
      pendingUpdateCount: info?.result?.pending_update_count ?? null
    });
  }

  const supplied = req.headers.get("x-telegram-bot-api-secret-token") ?? "";
  if (!sameSecret(expected, supplied)) return json({ error: "unauthorized" }, 401);

  let update: Record<string, unknown>;
  try { update = await req.json(); } catch { return json({ error: "invalid_json" }, 400); }
  const updateId = update.update_id;
  if (typeof updateId !== "number" || !Number.isSafeInteger(updateId)) {
    return json({ error: "invalid_update_id" }, 400);
  }

  const secretKeys = JSON.parse(Deno.env.get("SUPABASE_SECRET_KEYS") ?? "{}");
  const serviceKey = secretKeys.default;
  const supabaseUrl = Deno.env.get("SUPABASE_URL");
  if (!serviceKey || !supabaseUrl) return json({ error: "database_configuration_missing" }, 503);

  const supabase = createClient(supabaseUrl, serviceKey, {
    auth: { persistSession: false, autoRefreshToken: false },
  });
  const { data: insertedRows, error } = await supabase
    .from("telegram_updates")
    .upsert(
      { update_id: updateId, payload: update },
      { onConflict: "update_id", ignoreDuplicates: true },
    )
    .select("update_id");
  if (error) {
    console.error("telegram_update_queue_insert_failed", error.code ?? "unknown");
    return json({ error: "queue_unavailable" }, 500);
  }

  // Trigger the worker immediately for newly queued updates. The scheduled run remains a fallback.
  if (insertedRows?.length) {
    const workflowToken = Deno.env.get("GITHUB_WORKFLOW_TOKEN");
    if (workflowToken) {
      try {
        const dispatchResponse = await fetch(
          "https://api.github.com/repos/mrwael1773/al-muhawwil-al-thaki/actions/workflows/worker.yml/dispatches",
          {
            method: "POST",
            headers: {
              "Authorization": `Bearer ${workflowToken}`,
              "Accept": "application/vnd.github+json",
              "X-GitHub-Api-Version": "2022-11-28",
              "Content-Type": "application/json",
            },
            body: JSON.stringify({ ref: "main" }),
            signal: AbortSignal.timeout(4000),
          },
        );
        if (!dispatchResponse.ok) {
          console.warn("worker_dispatch_failed", dispatchResponse.status);
        }
      } catch (dispatchError) {
        console.warn("worker_dispatch_unavailable", String(dispatchError));
      }
    } else {
      console.warn("worker_dispatch_token_missing");
    }
  }

  // Fast acknowledgements happen here; heavy file conversion remains on GitHub Actions.
  const botToken = Deno.env.get("BOT_TOKEN");
  if (botToken) {
    try {
      const message = (update.message ?? {}) as Record<string, any>;
      const text = typeof message.text === "string" ? message.text.trim() : "";
      const chatId = message.chat?.id;
      const callbackQuery = (update.callback_query ?? {}) as Record<string, any>;
      if (chatId && /^\/start(?:@\w+)?(?:\s|$)/i.test(text)) {
        const startUserId = message.from?.id;
        if (typeof startUserId === "number") {
          const { error: resetError } = await supabase.from("telegram_user_state").upsert(
            { user_id: startUserId, data: {}, updated_at: new Date().toISOString() },
            { onConflict: "user_id" },
          );
          if (resetError) throw resetError;
        }
        await telegramCall(botToken, "sendMessage", {
          chat_id: chatId,
          text: "👋 أهلاً بك في المحوِّل الذكي\n\nاختر العملية التي تريد تنفيذها من الأزرار بالأسفل.\n\n🖼️ صورة إلى Word: استخراج الكتابة أو وضع الصورة داخل المستند.\n✍️ نص إلى ملف: تحويل النص المكتوب إلى Word أو PDF.\n📄 تحويل المستندات: PDF إلى Word أو Word إلى PDF.\n🧰 أدوات PDF: تقسيم الصفحات أو تقليل حجم الملف أو استخراج النص.\n🖼️ تغيير صيغة صورة: PNG أو JPG أو WEBP.\n📊 PDF إلى Excel: استخراج الجداول إلى Excel.\n🖨 PDF مصوّر إلى Word: قراءة الصفحات المصوّرة.\n🧠 تلخيص PDF: استخراج أهم الجمل محلياً.\n📦 التحويل الجماعي: تحويل حتى 5 ملفات من النوع نفسه في طلب واحد.\n\nبعد اختيار الخدمة، اتبع التعليمات وأرسل الملف المطلوب.",
          reply_markup: {
            inline_keyboard: [
              [{ text: "🖼️ تحويل صورة إلى Word", callback_data: "image_word" }],
              [{ text: "✍️ تحويل نص مكتوب إلى Word أو PDF", callback_data: "text_doc" }],
              [{ text: "📄 PDF إلى Word", callback_data: "pdf_word" }],
              [{ text: "📄 Word إلى PDF", callback_data: "word_pdf" }],
              [{ text: "🧾 تحويل صفحات PDF إلى صور", callback_data: "pdf_images" }],
              [{ text: "🔄 تغيير صيغة صورة (PNG / JPG / WEBP)", callback_data: "image_convert" }],
              [{ text: "🧰 أدوات PDF (تقسيم / ضغط / استخراج نص)", callback_data: "pdf_tools" }],
              [{ text: "📊 PDF إلى Excel", callback_data: "pdf_excel" }],
              [{ text: "🖨 PDF مصوّر إلى Word", callback_data: "pdf_ocr_word" }],
              [{ text: "🧠 تلخيص PDF", callback_data: "pdf_summary" }],
              [{ text: "📦 تحويل عدة ملفات", callback_data: "batch_start" }],
              [{ text: "❓ شرح الخدمات وطريقة الاستخدام", callback_data: "help" }],
            ],
          },
        });
      } else if (chatId && /^\/help(?:@\w+)?(?:\s|$)/i.test(text)) {
        await telegramCall(botToken, "sendMessage", {
          chat_id: chatId,
          text: "أرسل النص أو الصورة أو الملف الذي تريد معالجته. الحد الأقصى لحجم الملف 20 ميغابايت، وملفات PDF حتى 30 صفحة.\nتُحفظ النصوص والملفات المجمعة مؤقتاً لإتمام الطلب، ثم تُحذف بعد اكتماله أو بعد 24 ساعة من عدم النشاط.",
        });
      } else if (chatId && text.startsWith("/")) {
        await telegramCall(botToken, "sendMessage", {
          chat_id: chatId,
          text: "الأمر غير معروف. استخدم /start لعرض قائمة الخدمات أو /help للمساعدة.",
        });
      } else if (callbackQuery.id) {
        const callbackData = String(callbackQuery.data ?? "");
        const callbackUserId = callbackQuery.from?.id;
        if (typeof callbackUserId === "number") {
          const { data: savedState, error: readStateError } = await supabase
            .from("telegram_user_state")
            .select("data")
            .eq("user_id", callbackUserId)
            .maybeSingle();
          if (readStateError) throw readStateError;
          const nextState = { ...(savedState?.data ?? {}) };
          if (["home", "help", "image_word", "pdf_tools"].includes(callbackData)) {
            for (const key of Object.keys(nextState)) delete nextState[key];
          } else if (callbackData === "batch_start") {
            nextState.batch_mode = true;
            nextState.queued_files = [];
            delete nextState.operation;
            delete nextState.pending_text;
          } else if (callbackData.startsWith("batch_") && callbackData !== "batch_finish") {
            const batchOperation = callbackData.slice(6);
            nextState.batch_mode = true;
            nextState.operation = batchOperation;
            nextState.queued_files = [];
            delete nextState.pending_text;
          } else if (callbackData === "batch_finish") {
            // Keep the queue intact; the GitHub worker consumes it.
          } else if (callbackData === "text_doc") {
            delete nextState.batch_mode;
            nextState.operation = "text_doc";
            delete nextState.pending_text;
            delete nextState.queued_files;
          } else if (["img_ocr", "img_embed", "pdf_word", "word_pdf", "pdf_images", "pdf_split", "pdf_compress", "pdf_text", "image_convert", "pdf_excel", "pdf_ocr_word", "pdf_summary"].includes(callbackData)) {
            delete nextState.batch_mode;
            nextState.operation = callbackData;
            delete nextState.pending_text;
            delete nextState.queued_files;
            if (callbackData === "image_convert") delete nextState.target_format;
          } else if (callbackData.startsWith("fmt_")) {
            nextState.target_format = callbackData.slice(4).toUpperCase();
          }
          const { error: saveStateError } = await supabase.from("telegram_user_state").upsert(
            { user_id: callbackUserId, data: nextState, updated_at: new Date().toISOString() },
            { onConflict: "user_id" },
          );
          if (saveStateError) throw saveStateError;
        }
        await telegramCall(botToken, "answerCallbackQuery", { callback_query_id: callbackQuery.id });
        const callbackMessage = callbackQuery.message ?? {};
        const callbackChatId = callbackMessage.chat?.id;
        const messageId = callbackMessage.message_id;

        if (callbackChatId && messageId) {
          const emptyKeyboard = { inline_keyboard: [] };
          const backKeyboard = { inline_keyboard: [[{ text: "رجوع إلى القائمة", callback_data: "home" }]] };
          const mainKeyboard = {
            inline_keyboard: [
              [{ text: "🖼️ تحويل صورة إلى Word", callback_data: "image_word" }],
              [{ text: "✍️ تحويل نص مكتوب إلى Word أو PDF", callback_data: "text_doc" }],
              [{ text: "📄 PDF إلى Word", callback_data: "pdf_word" }],
              [{ text: "📄 Word إلى PDF", callback_data: "word_pdf" }],
              [{ text: "🧾 تحويل صفحات PDF إلى صور", callback_data: "pdf_images" }],
              [{ text: "🔄 تغيير صيغة صورة (PNG / JPG / WEBP)", callback_data: "image_convert" }],
              [{ text: "🧰 أدوات PDF (تقسيم / ضغط / استخراج نص)", callback_data: "pdf_tools" }],
              [{ text: "📊 PDF إلى Excel", callback_data: "pdf_excel" }],
              [{ text: "🖨 PDF مصوّر إلى Word", callback_data: "pdf_ocr_word" }],
              [{ text: "🧠 تلخيص PDF", callback_data: "pdf_summary" }],
              [{ text: "📦 تحويل عدة ملفات", callback_data: "batch_start" }],
              [{ text: "❓ شرح الخدمات وطريقة الاستخدام", callback_data: "help" }],
            ],
          };
          let responseText: string | null = null;
          let replyMarkup: Record<string, unknown> = emptyKeyboard;

          if (callbackData === "home") {
            responseText = "👋 أهلاً بك في المحوِّل الذكي\n\nاختر العملية التي تريد تنفيذها من الأزرار بالأسفل.\n\n🖼️ صورة إلى Word: استخراج الكتابة أو وضع الصورة داخل المستند.\n✍️ نص إلى ملف: تحويل النص المكتوب إلى Word أو PDF.\n📄 تحويل المستندات: PDF إلى Word أو Word إلى PDF.\n🧰 أدوات PDF: تقسيم الصفحات أو تقليل حجم الملف أو استخراج النص.\n🖼️ تغيير صيغة صورة: PNG أو JPG أو WEBP.\n\nبعد اختيار الخدمة، اتبع التعليمات وأرسل الملف المطلوب.";
            replyMarkup = mainKeyboard;
          } else if (callbackData === "help") {
            responseText = "❓ طريقة الاستخدام\n\n1️⃣ اضغط على الخدمة المناسبة من القائمة.\n2️⃣ اقرأ التعليمات التي تظهر لك.\n3️⃣ أرسل النص أو الملف المطلوب فقط.\n4️⃣ انتظر حتى يكتمل التحويل؛ قد تستغرق المعالجة 5 دقائق أو أكثر.\n\n📦 الحد الأقصى لحجم الملف: 20 ميغابايت.\n📄 الحد الأقصى لملف PDF: 30 صفحة.\n📦 التحويل الجماعي: حتى 5 ملفات من النوع نفسه، بإجمالي 50 ميغابايت.\n\nالخدمات الجديدة:\n• PDF إلى Excel: أرسل ملفاً يحتوي على جداول واضحة.\n• PDF مصوّر إلى Word: أرسل ملف PDF ممسوحاً ضوئياً.\n• تلخيص PDF: أرسل PDF يحتوي على نص قابل للاستخراج.\n\nأمثلة:\n• تريد استخراج كتابة من صورة؟ اختر «تحويل صورة إلى Word» ثم «استخراج الكتابة».\n• لديك نص وتريد ملفاً؟ اختر «تحويل نص مكتوب إلى Word أو PDF».\n• تريد تقليل حجم PDF؟ اختر «أدوات PDF» ثم «تقليل حجم ملف PDF».";
            replyMarkup = backKeyboard;
          } else if (callbackData === "batch_start") {
            responseText = "📦 التحويل الجماعي\\n\\nاختر نوع التحويل، ثم أرسل حتى 5 ملفات من النوع نفسه. بعد إرسال الملفات اضغط «إنهاء التحويل». الحد الإجمالي 50 ميغابايت.";
            replyMarkup = { inline_keyboard: [
              [{ text: "PDF إلى Word", callback_data: "batch_pdf_word" }],
              [{ text: "Word إلى PDF", callback_data: "batch_word_pdf" }],
              [{ text: "PDF إلى صور", callback_data: "batch_pdf_images" }],
              [{ text: "PDF إلى Excel", callback_data: "batch_pdf_excel" }],
              [{ text: "PDF مصوّر إلى Word", callback_data: "batch_pdf_ocr_word" }],
              [{ text: "تلخيص PDF", callback_data: "batch_pdf_summary" }],
              [{ text: "صورة إلى Word (استخراج النص)", callback_data: "batch_img_ocr" }],
              [{ text: "تحويل الصور إلى PNG", callback_data: "batch_image_convert" }],
              [{ text: "رجوع", callback_data: "home" }],
            ] };
          } else if (callbackData.startsWith("batch_") && callbackData !== "batch_finish") {
            const batchNames: Record<string, string> = {
              batch_pdf_word: "PDF إلى Word", batch_word_pdf: "Word إلى PDF",
              batch_pdf_images: "PDF إلى صور", batch_pdf_excel: "PDF إلى Excel",
              batch_pdf_ocr_word: "PDF مصوّر إلى Word", batch_pdf_summary: "تلخيص PDF",
              batch_img_ocr: "صورة إلى Word", batch_image_convert: "تحويل صيغة الصور",
            };
            responseText = `تم اختيار التحويل الجماعي: ${batchNames[callbackData] ?? "الخدمة المحددة"}. أرسل حتى 5 ملفات، ثم اضغط «إنهاء التحويل» عند الانتهاء.`;
            replyMarkup = { inline_keyboard: [
              [{ text: "✅ إنهاء التحويل", callback_data: "batch_finish" }],
              [{ text: "إلغاء والعودة", callback_data: "home" }],
            ] };
          } else if (callbackData === "batch_finish") {
            responseText = "⏳ جارٍ تجهيز ملفاتك للتحويل الجماعي. انتظر وصول النتائج.";
          } else if (callbackData === "image_word") {
            responseText = "🖼️ تحويل صورة إلى Word\n\nاختر ما تريد فعله بالصورة:\n• استخراج الكتابة: يجعل النص داخل الصورة قابلاً للتعديل.\n• إدراج الصورة كما هي: يضع الصورة داخل ملف Word دون استخراج الكتابة.";
            replyMarkup = { inline_keyboard: [
              [{ text: "📝 استخراج الكتابة من الصورة", callback_data: "img_ocr" }],
              [{ text: "🖼️ وضع الصورة داخل Word كما هي", callback_data: "img_embed" }],
              [{ text: "رجوع", callback_data: "home" }],
            ] };
          } else if (callbackData === "pdf_tools") {
            responseText = "🧰 أدوات PDF\n\nاختر العملية المناسبة:\n• تقسيم PDF: إنشاء ملف PDF مستقل لكل صفحة.\n• ضغط PDF: محاولة تقليل حجم الملف.\n• استخراج النص: حفظ النص الموجود داخل صفحات PDF في ملف نصي.";
            replyMarkup = { inline_keyboard: [
              [{ text: "✂️ تقسيم PDF إلى ملفات منفصلة", callback_data: "pdf_split" }],
              [{ text: "📦 تقليل حجم ملف PDF", callback_data: "pdf_compress" }],
              [{ text: "📝 استخراج النص من PDF", callback_data: "pdf_text" }],
              [{ text: "رجوع", callback_data: "home" }],
            ] };
          } else if (callbackData === "image_convert") {
            responseText = "🔄 تغيير صيغة صورة\n\nاختر الصيغة الجديدة، ثم أرسل الصورة التي تريد تحويلها.";
            replyMarkup = { inline_keyboard: [
              [{ text: "PNG", callback_data: "fmt_png" }, { text: "JPG", callback_data: "fmt_jpg" }, { text: "WEBP", callback_data: "fmt_webp" }],
              [{ text: "رجوع", callback_data: "home" }],
            ] };
          } else if (callbackData === "text_doc") {
            responseText = "✍️ تحويل نص مكتوب إلى ملف\n\nأرسل النص في رسالة. بعد استلامه ستختار Word أو PDF.";
          } else if (callbackData === "img_ocr") {
            responseText = "📝 أرسل صورة واضحة تحتوي على كتابة، وسأحاول استخراج النص منها ووضعه في ملف Word قابل للتعديل.";
          } else if (callbackData === "img_embed") {
            responseText = "🖼️ أرسل الصورة التي تريد وضعها داخل ملف Word كما هي، دون استخراج الكتابة.";
          } else if (callbackData === "pdf_word") {
            responseText = "📄 أرسل ملف PDF وسأحوّله إلى مستند Word بصيغة DOCX.";
          } else if (callbackData === "word_pdf") {
            responseText = "📄 أرسل ملف Word بصيغة DOCX وسأحوّله إلى PDF.";
          } else if (callbackData === "pdf_images") {
            responseText = "🧾 أرسل ملف PDF وسأحوّل كل صفحة فيه إلى صورة PNG منفصلة.";
          } else if (callbackData === "pdf_split") {
            responseText = "أرسل ملف PDF. سيتم تحويل كل صفحة إلى ملف PDF مستقل، بحيث يمكنك فتح كل صفحة أو مشاركتها بشكل منفصل.";
          } else if (callbackData === "pdf_compress") {
            responseText = "أرسل ملف PDF لمحاولة تقليل حجمه. قد يختلف مقدار التخفيض حسب محتوى الملف.";
          } else if (callbackData === "pdf_text") {
            responseText = "أرسل ملف PDF لاستخراج النص منه.";
          } else if (callbackData === "pdf_excel") {
            responseText = "أرسل ملف PDF يحتوي على جداول واضحة لاستخراجها إلى Excel.";
          } else if (callbackData === "pdf_ocr_word") {
            responseText = "أرسل PDF ممسوحاً ضوئياً لتحويل النص المقروء إلى Word. تعتمد النتيجة على وضوح الصفحات.";
          } else if (callbackData === "pdf_summary") {
            responseText = "أرسل PDF نصياً للحصول على ملخص أولي يستخرج أهم الجمل محلياً، دون API ذكاء اصطناعي.";
          } else if (callbackData.startsWith("fmt_")) {
            responseText = "تم اختيار الصيغة المطلوبة. أرسل الصورة الآن.";
          } else if (callbackData === "text_as_docx" || callbackData === "text_as_pdf") {
            responseText = "⏳ جارٍ العمل على طلبك. يُرجى الانتظار مدة لا تقل عن 5 دقائق؛ وسنرسل إليك النتيجة فور اكتمال المعالجة.";
          }

          if (responseText !== null) {
            await telegramCall(botToken, "editMessageText", {
              chat_id: callbackChatId,
              message_id: messageId,
              text: responseText,
              reply_markup: replyMarkup,
            });
          }
        }
      } else if (chatId && (message.video || message.audio || message.voice || message.animation || message.sticker || message.video_note)) {
        await telegramCall(botToken, "sendMessage", {
          chat_id: chatId,
          text: "هذا النوع من الوسائط غير مدعوم حالياً. أرسل صورة أو ملف PDF أو Word أو نصاً حسب الخدمة المختارة.",
        });
      } else if (chatId && (message.document || message.photo)) {
        const senderId = message.from?.id;
        const { data: senderState, error: senderStateError } = typeof senderId === "number"
          ? await supabase.from("telegram_user_state").select("data").eq("user_id", senderId).maybeSingle()
          : { data: null, error: null };
        if (senderStateError) throw senderStateError;
        const operation = senderState?.data?.operation;
        const notice = senderState?.data?.batch_mode
          ? "تم استلام الملف. أرسل ملفاً آخر أو اضغط «إنهاء التحويل» لمعالجة الملفات المجمعة."
          : !operation
            ? "اختر الخدمة أولاً من القائمة بالضغط على /start."
            : operation === "text_doc"
              ? "الخدمة المحددة تستقبل نصاً. أرسل النص مباشرة في رسالة."
              : "تم استلام ملفك بنجاح. ⏳ جارٍ العمل على طلبك، يُرجى الانتظار مدة لا تقل عن 5 دقائق. سنرسل إليك النتيجة فور اكتمال المعالجة.";
        await telegramCall(botToken, "sendMessage", {
          chat_id: chatId,
          text: notice,

        });
      } else if (chatId && text && !text.startsWith("/")) {
        const senderId = message.from?.id;
        const { data: senderState, error: senderStateError } = typeof senderId === "number"
          ? await supabase.from("telegram_user_state").select("data").eq("user_id", senderId).maybeSingle()
          : { data: null, error: null };
        if (senderStateError) throw senderStateError;
        const operation = senderState?.data?.operation;
        if (operation === "text_doc") {
          await telegramCall(botToken, "sendMessage", {
            chat_id: chatId,
            text: "تم استلام النص. اختر الصيغة التي تريدها:",
            reply_markup: {
              inline_keyboard: [
                [{ text: "Word", callback_data: "text_as_docx" }, { text: "PDF", callback_data: "text_as_pdf" }],
                [{ text: "إلغاء", callback_data: "home" }],
              ],
            },
          });
        } else if (operation) {
          await telegramCall(botToken, "sendMessage", {
            chat_id: chatId,
            text: "الخدمة المحددة تتطلب إرسال ملف أو صورة، وليس نصاً. أرسل الملف المطلوب أو اختر خدمة أخرى من /start.",
          });
        } else {
          await telegramCall(botToken, "sendMessage", {
            chat_id: chatId,
            text: "اختر الخدمة أولاً من القائمة بالضغط على /start.",
          });
        }
      }
    } catch (ackError) {
      console.warn("telegram_immediate_ack_failed", String(ackError));
    }
  }
  return json({ ok: true });
});