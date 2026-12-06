package com.meirww.meetingscribe

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class ReadyNotificationPolicyTest {

    private val now = 1_800_000_000_000L
    private val hour = 60L * 60 * 1000

    @Test
    fun duplicateUploadNeverNotifies() {
        assertFalse(ReadyNotificationPolicy.shouldTrackStatus(true, true, now - 1_000, now))
        assertFalse(ReadyNotificationPolicy.shouldTrackStatus(true, false, 0, now))
    }

    @Test
    fun freshCallNotifies() {
        assertTrue(ReadyNotificationPolicy.shouldTrackStatus(false, true, now - 5 * 60_000, now))
    }

    @Test
    fun reimportedOldCallIsSilent() {
        assertFalse(ReadyNotificationPolicy.shouldTrackStatus(false, true, now - 3 * 24 * hour, now))
    }

    @Test
    fun userInitiatedOldRecordingStillNotifies() {
        assertTrue(ReadyNotificationPolicy.shouldTrackStatus(false, false, now - 3 * 24 * hour, now))
    }

    @Test
    fun unknownRecordedAtNotifies() {
        assertTrue(ReadyNotificationPolicy.shouldTrackStatus(false, true, 0, now))
    }
}
