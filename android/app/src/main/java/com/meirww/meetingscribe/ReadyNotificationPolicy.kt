package com.meirww.meetingscribe

/**
 * מתי מותר להקפיץ "ההקלטה מוכנה". לוגיקה טהורה, כדי שאפשר לבדוק אותה ב-JVM.
 *
 * ההתראה נועדה להודיע על הקלטה *חדשה* שסיימה להתעבד. שני מקרים הפכו אותה
 * להתראה על הקלטה שאיש לא ביקש ושלא נראית בראש "ההקלטות שלי":
 *
 *  1. העלאה כפולה: השרת מזהה את אותו מקור (client_upload_id), מחזיר את הרשומה
 *     הישנה עם `duplicate: true` ובלי עיבוד, והאפליקציה ראתה "done" מיד והקפיצה
 *     התראה עם הכותרת הישנה. ראה backend/app/main.py.
 *  2. ייבוא מחדש של שיחה ישנה מ-cally (סימון "כבר יובא" אבד, או שהשרת מחק
 *     את הרשומה בניקוי האוטומטי): השרת מעבד אותה כחדשה, וההקלטה מופיעה עמוק
 *     ברשימה לפי התאריך המקורי שלה.
 */
object ReadyNotificationPolicy {

    /**
     * שיחה מיובאת שהסתיימה לפני יותר מזה היא לא שיחה שנגמרה הרגע. ייבוא רגיל
     * מתרחש שניות אחרי הניתוק; גם אחרי הפסקה ארוכה של Shizuku (אתחול ידני
     * ביום המחרת) ההתראה על שיחה בת יום כבר לא מועילה - ההקלטה בהיסטוריה.
     */
    const val STALE_CALL_MS = 12L * 60 * 60 * 1000

    fun shouldTrackStatus(
        isDuplicate: Boolean,
        isCallImport: Boolean,
        recordedAtMillis: Long,
        nowMillis: Long,
    ): Boolean = when {
        isDuplicate -> false
        isCallImport && recordedAtMillis > 0 && nowMillis - recordedAtMillis > STALE_CALL_MS -> false
        else -> true
    }
}
