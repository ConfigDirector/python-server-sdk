from __future__ import annotations

import sys

from configdirector._transport.retry_of_a_failed_request import (
    AnotherFailedPoll,
    AnotherFailure,
    FailedPoll,
    FailedRequest,
    RejectedTelemetryReport,
    RejectionLoggedAsAWarning,
    RejectionReportedInFull,
    RetryOfAFailedRequest,
    is_rejection_status,
    retry_of_a_failed_poll,
    retry_of_a_failed_request,
    telemetry_pause_after_a_rejected_report,
    wait_in_words,
)

RANDOM_FRACTION_OF_THE_SHORTEST_WAIT = 0.0
RANDOM_FRACTION_OF_THE_LONGEST_WAIT = 1 - sys.float_info.epsilon


def rejection(rejections_in_a_row_before: int, random_fraction: float) -> RetryOfAFailedRequest:
    return retry_of_a_failed_request(
        FailedRequest(
            request_rejected=True,
            rejections_in_a_row_before=rejections_in_a_row_before,
            failed_attempts_in_a_row=rejections_in_a_row_before + 1,
            application_asked_for_the_request=False,
            random_fraction=random_fraction,
        )
    )


def another_failure(failed_attempts_in_a_row: int, random_fraction: float) -> RetryOfAFailedRequest:
    return retry_of_a_failed_request(
        FailedRequest(
            request_rejected=False,
            rejections_in_a_row_before=0,
            failed_attempts_in_a_row=failed_attempts_in_a_row,
            application_asked_for_the_request=False,
            random_fraction=random_fraction,
        )
    )


class TestIsRejectionStatus:
    def test_a_400_is_a_rejection(self) -> None:
        assert is_rejection_status(400) is True

    def test_a_401_is_a_rejection(self) -> None:
        assert is_rejection_status(401) is True

    def test_a_404_is_a_rejection(self) -> None:
        assert is_rejection_status(404) is True

    def test_a_499_is_a_rejection(self) -> None:
        assert is_rejection_status(499) is True

    def test_a_429_is_not_a_rejection(self) -> None:
        assert is_rejection_status(429) is False

    def test_a_500_is_not_a_rejection(self) -> None:
        assert is_rejection_status(500) is False

    def test_a_200_is_not_a_rejection(self) -> None:
        assert is_rejection_status(200) is False

    def test_an_attempt_without_a_status_is_not_a_rejection(self) -> None:
        assert is_rejection_status(None) is False


class TestTheWaitAfterARejectedRequest:
    def test_is_at_least_30_seconds_after_the_first_rejection(self) -> None:
        assert rejection(0, RANDOM_FRACTION_OF_THE_SHORTEST_WAIT).wait_seconds == 30.0

    def test_is_under_1_minute_after_the_first_rejection(self) -> None:
        assert rejection(0, RANDOM_FRACTION_OF_THE_LONGEST_WAIT).wait_seconds == 59.999

    def test_is_at_least_1_minute_after_the_second_rejection_in_a_row(self) -> None:
        assert rejection(1, RANDOM_FRACTION_OF_THE_SHORTEST_WAIT).wait_seconds == 60.0

    def test_is_under_2_minutes_after_the_second_rejection_in_a_row(self) -> None:
        assert rejection(1, RANDOM_FRACTION_OF_THE_LONGEST_WAIT).wait_seconds == 119.999

    def test_is_at_least_2_minutes_after_the_third_rejection_in_a_row(self) -> None:
        assert rejection(2, RANDOM_FRACTION_OF_THE_SHORTEST_WAIT).wait_seconds == 120.0

    def test_is_under_4_minutes_after_the_third_rejection_in_a_row(self) -> None:
        assert rejection(2, RANDOM_FRACTION_OF_THE_LONGEST_WAIT).wait_seconds == 239.999

    def test_is_at_least_4_minutes_after_the_fourth_rejection_in_a_row(self) -> None:
        assert rejection(3, RANDOM_FRACTION_OF_THE_SHORTEST_WAIT).wait_seconds == 240.0

    def test_is_under_8_minutes_after_the_fourth_rejection_in_a_row(self) -> None:
        assert rejection(3, RANDOM_FRACTION_OF_THE_LONGEST_WAIT).wait_seconds == 479.999

    def test_is_at_least_8_minutes_after_the_fifth_rejection_in_a_row(self) -> None:
        assert rejection(4, RANDOM_FRACTION_OF_THE_SHORTEST_WAIT).wait_seconds == 480.0

    def test_is_under_16_minutes_after_the_fifth_rejection_in_a_row(self) -> None:
        assert rejection(4, RANDOM_FRACTION_OF_THE_LONGEST_WAIT).wait_seconds == 959.999

    def test_is_at_least_16_minutes_after_the_sixth_rejection_in_a_row(self) -> None:
        assert rejection(5, RANDOM_FRACTION_OF_THE_SHORTEST_WAIT).wait_seconds == 960.0

    def test_is_under_32_minutes_after_the_sixth_rejection_in_a_row(self) -> None:
        assert rejection(5, RANDOM_FRACTION_OF_THE_LONGEST_WAIT).wait_seconds == 1_919.999

    def test_is_at_least_30_minutes_after_the_seventh_rejection_in_a_row(self) -> None:
        assert rejection(6, RANDOM_FRACTION_OF_THE_SHORTEST_WAIT).wait_seconds == 1_800.0

    def test_is_under_60_minutes_after_the_seventh_rejection_in_a_row(self) -> None:
        assert rejection(6, RANDOM_FRACTION_OF_THE_LONGEST_WAIT).wait_seconds == 3_599.999

    def test_is_at_least_30_minutes_after_the_twentieth_rejection_in_a_row(self) -> None:
        assert rejection(19, RANDOM_FRACTION_OF_THE_SHORTEST_WAIT).wait_seconds == 1_800.0

    def test_is_under_60_minutes_after_the_twentieth_rejection_in_a_row(self) -> None:
        assert rejection(19, RANDOM_FRACTION_OF_THE_LONGEST_WAIT).wait_seconds == 3_599.999

    def test_counts_the_rejection_in_the_run(self) -> None:
        assert rejection(3, RANDOM_FRACTION_OF_THE_SHORTEST_WAIT).rejections_in_a_row == 4


class TestHowARejectedRequestIsReported:
    def test_the_first_rejection_of_a_run_is_reported_in_full(self) -> None:
        assert isinstance(rejection(0, RANDOM_FRACTION_OF_THE_SHORTEST_WAIT), RejectionReportedInFull)

    def test_a_later_rejection_of_a_run_is_logged_as_a_warning(self) -> None:
        assert isinstance(rejection(1, RANDOM_FRACTION_OF_THE_SHORTEST_WAIT), RejectionLoggedAsAWarning)

    def test_a_later_rejection_of_a_request_the_application_asked_for_is_reported_in_full(self) -> None:
        retry = retry_of_a_failed_request(
            FailedRequest(
                request_rejected=True,
                rejections_in_a_row_before=2,
                failed_attempts_in_a_row=1,
                application_asked_for_the_request=True,
                random_fraction=RANDOM_FRACTION_OF_THE_SHORTEST_WAIT,
            )
        )

        assert retry == RejectionReportedInFull(rejections_in_a_row=3, wait_seconds=120.0)


class TestTheWaitAfterAnotherFailure:
    def test_is_at_least_1_second_after_the_first_failed_attempt(self) -> None:
        assert another_failure(1, RANDOM_FRACTION_OF_THE_SHORTEST_WAIT).wait_seconds == 1.0

    def test_is_under_2_seconds_after_the_first_failed_attempt(self) -> None:
        assert another_failure(1, RANDOM_FRACTION_OF_THE_LONGEST_WAIT).wait_seconds == 1.999

    def test_is_at_least_4_seconds_after_the_third_failed_attempt_in_a_row(self) -> None:
        assert another_failure(3, RANDOM_FRACTION_OF_THE_SHORTEST_WAIT).wait_seconds == 4.0

    def test_is_under_8_seconds_after_the_third_failed_attempt_in_a_row(self) -> None:
        assert another_failure(3, RANDOM_FRACTION_OF_THE_LONGEST_WAIT).wait_seconds == 7.999

    def test_is_at_least_256_seconds_after_the_ninth_failed_attempt_in_a_row(self) -> None:
        assert another_failure(9, RANDOM_FRACTION_OF_THE_SHORTEST_WAIT).wait_seconds == 256.0

    def test_is_under_512_seconds_after_the_ninth_failed_attempt_in_a_row(self) -> None:
        assert another_failure(9, RANDOM_FRACTION_OF_THE_LONGEST_WAIT).wait_seconds == 511.999

    def test_is_at_least_256_seconds_after_the_thirtieth_failed_attempt_in_a_row(self) -> None:
        assert another_failure(30, RANDOM_FRACTION_OF_THE_SHORTEST_WAIT).wait_seconds == 256.0

    def test_is_under_512_seconds_after_the_thirtieth_failed_attempt_in_a_row(self) -> None:
        assert another_failure(30, RANDOM_FRACTION_OF_THE_LONGEST_WAIT).wait_seconds == 511.999

    def test_is_not_a_rejection(self) -> None:
        assert isinstance(another_failure(1, RANDOM_FRACTION_OF_THE_SHORTEST_WAIT), AnotherFailure)

    def test_leaves_the_count_of_rejections_in_a_row_as_it_was(self) -> None:
        retry = retry_of_a_failed_request(
            FailedRequest(
                request_rejected=False,
                rejections_in_a_row_before=3,
                failed_attempts_in_a_row=4,
                application_asked_for_the_request=False,
                random_fraction=RANDOM_FRACTION_OF_THE_SHORTEST_WAIT,
            )
        )

        assert retry.rejections_in_a_row == 3


class TestTheWaitAfterAFailedPoll:
    def test_a_rejected_poll_waits_out_the_rejection_wait_when_it_is_longer_than_the_polling_interval(
        self,
    ) -> None:
        retry = retry_of_a_failed_poll(
            FailedPoll(
                poll_rejected=True,
                rejections_in_a_row_before=1,
                application_asked_for_the_poll=False,
                random_fraction=RANDOM_FRACTION_OF_THE_SHORTEST_WAIT,
                polling_interval_seconds=30.0,
            )
        )

        assert retry == RejectionLoggedAsAWarning(rejections_in_a_row=2, wait_seconds=60.0)

    def test_a_rejected_poll_waits_out_the_polling_interval_when_it_is_longer_than_the_rejection_wait(
        self,
    ) -> None:
        retry = retry_of_a_failed_poll(
            FailedPoll(
                poll_rejected=True,
                rejections_in_a_row_before=0,
                application_asked_for_the_poll=False,
                random_fraction=RANDOM_FRACTION_OF_THE_LONGEST_WAIT,
                polling_interval_seconds=300.0,
            )
        )

        assert retry == RejectionReportedInFull(rejections_in_a_row=1, wait_seconds=300.0)

    def test_the_seventh_rejected_poll_in_a_row_waits_up_to_60_minutes(self) -> None:
        retry = retry_of_a_failed_poll(
            FailedPoll(
                poll_rejected=True,
                rejections_in_a_row_before=6,
                application_asked_for_the_poll=False,
                random_fraction=RANDOM_FRACTION_OF_THE_LONGEST_WAIT,
                polling_interval_seconds=300.0,
            )
        )

        assert retry == RejectionLoggedAsAWarning(rejections_in_a_row=7, wait_seconds=3_599.999)

    def test_a_rejected_poll_adds_one_to_the_rejections_in_a_row(self) -> None:
        retry = retry_of_a_failed_poll(
            FailedPoll(
                poll_rejected=True,
                rejections_in_a_row_before=2,
                application_asked_for_the_poll=False,
                random_fraction=RANDOM_FRACTION_OF_THE_SHORTEST_WAIT,
                polling_interval_seconds=30.0,
            )
        )

        assert retry.rejections_in_a_row == 3

    def test_the_first_rejected_poll_of_a_run_is_reported_in_full(self) -> None:
        retry = retry_of_a_failed_poll(
            FailedPoll(
                poll_rejected=True,
                rejections_in_a_row_before=0,
                application_asked_for_the_poll=False,
                random_fraction=RANDOM_FRACTION_OF_THE_SHORTEST_WAIT,
                polling_interval_seconds=30.0,
            )
        )

        assert isinstance(retry, RejectionReportedInFull)

    def test_a_later_rejected_poll_of_a_run_is_logged_as_a_warning(self) -> None:
        retry = retry_of_a_failed_poll(
            FailedPoll(
                poll_rejected=True,
                rejections_in_a_row_before=1,
                application_asked_for_the_poll=False,
                random_fraction=RANDOM_FRACTION_OF_THE_SHORTEST_WAIT,
                polling_interval_seconds=30.0,
            )
        )

        assert isinstance(retry, RejectionLoggedAsAWarning)

    def test_a_later_rejected_poll_the_application_asked_for_is_reported_in_full(self) -> None:
        retry = retry_of_a_failed_poll(
            FailedPoll(
                poll_rejected=True,
                rejections_in_a_row_before=1,
                application_asked_for_the_poll=True,
                random_fraction=RANDOM_FRACTION_OF_THE_SHORTEST_WAIT,
                polling_interval_seconds=30.0,
            )
        )

        assert isinstance(retry, RejectionReportedInFull)

    def test_a_poll_that_failed_without_being_rejected_is_another_failure(self) -> None:
        retry = retry_of_a_failed_poll(
            FailedPoll(
                poll_rejected=False,
                rejections_in_a_row_before=0,
                application_asked_for_the_poll=False,
                random_fraction=RANDOM_FRACTION_OF_THE_SHORTEST_WAIT,
                polling_interval_seconds=30.0,
            )
        )

        assert isinstance(retry, AnotherFailedPoll)

    def test_a_poll_that_failed_without_being_rejected_leaves_the_rejections_in_a_row_as_they_were(
        self,
    ) -> None:
        retry = retry_of_a_failed_poll(
            FailedPoll(
                poll_rejected=False,
                rejections_in_a_row_before=3,
                application_asked_for_the_poll=False,
                random_fraction=RANDOM_FRACTION_OF_THE_SHORTEST_WAIT,
                polling_interval_seconds=30.0,
            )
        )

        assert retry.rejections_in_a_row == 3


class TestTheTelemetryPauseAfterARejectedReport:
    def test_is_at_least_30_seconds_after_the_first_rejected_report(self) -> None:
        pause = telemetry_pause_after_a_rejected_report(
            RejectedTelemetryReport(
                rejected_reports_in_a_row_before=0, random_fraction=RANDOM_FRACTION_OF_THE_SHORTEST_WAIT
            )
        )

        assert pause.pause_seconds == 30.0

    def test_is_under_1_minute_after_the_first_rejected_report(self) -> None:
        pause = telemetry_pause_after_a_rejected_report(
            RejectedTelemetryReport(
                rejected_reports_in_a_row_before=0, random_fraction=RANDOM_FRACTION_OF_THE_LONGEST_WAIT
            )
        )

        assert pause.pause_seconds == 59.999

    def test_is_at_least_2_minutes_after_the_third_rejected_report_in_a_row(self) -> None:
        pause = telemetry_pause_after_a_rejected_report(
            RejectedTelemetryReport(
                rejected_reports_in_a_row_before=2, random_fraction=RANDOM_FRACTION_OF_THE_SHORTEST_WAIT
            )
        )

        assert pause.pause_seconds == 120.0

    def test_is_under_60_minutes_after_the_twentieth_rejected_report_in_a_row(self) -> None:
        pause = telemetry_pause_after_a_rejected_report(
            RejectedTelemetryReport(
                rejected_reports_in_a_row_before=19, random_fraction=RANDOM_FRACTION_OF_THE_LONGEST_WAIT
            )
        )

        assert pause.pause_seconds == 3_599.999

    def test_counts_the_rejected_report_in_the_run(self) -> None:
        pause = telemetry_pause_after_a_rejected_report(
            RejectedTelemetryReport(
                rejected_reports_in_a_row_before=2, random_fraction=RANDOM_FRACTION_OF_THE_SHORTEST_WAIT
            )
        )

        assert pause.rejected_reports_in_a_row == 3


class TestWaitInWords:
    def test_names_a_wait_under_a_minute_in_whole_seconds(self) -> None:
        assert wait_in_words(43.2) == "43 seconds"

    def test_names_a_wait_of_one_second_in_the_singular(self) -> None:
        assert wait_in_words(1.0) == "1 second"

    def test_names_a_wait_that_rounds_up_to_sixty_seconds_as_a_minute(self) -> None:
        assert wait_in_words(59.999) == "1 minute"

    def test_names_a_wait_of_a_minute_in_the_singular(self) -> None:
        assert wait_in_words(60.0) == "1 minute"

    def test_names_a_longer_wait_in_whole_minutes(self) -> None:
        assert wait_in_words(2_700.0) == "45 minutes"

    def test_rounds_a_wait_ending_in_half_a_second_up(self) -> None:
        assert wait_in_words(44.5) == "45 seconds"
