package org.egovframe.cloud.reserverequestservice.service;

import java.time.Duration;
import java.util.concurrent.TimeUnit;

import org.egovframe.cloud.reserverequestservice.api.dto.ReserveResponseDto;
import org.springframework.amqp.rabbit.connection.CorrelationData;
import org.springframework.amqp.support.AmqpHeaders;
import org.springframework.cloud.stream.function.StreamBridge;
import org.springframework.messaging.support.MessageBuilder;
import org.springframework.r2dbc.core.DatabaseClient;
import org.springframework.scheduling.annotation.EnableScheduling;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Component;
import org.springframework.transaction.ReactiveTransactionManager;
import org.springframework.transaction.reactive.TransactionalOperator;

import reactor.core.publisher.Mono;
import reactor.core.scheduler.Schedulers;

@Component
@EnableScheduling
class ReservationOutbox {
    private final DatabaseClient db;
    private final TransactionalOperator transaction;
    private final StreamBridge stream;

    ReservationOutbox(DatabaseClient db, ReactiveTransactionManager manager, StreamBridge stream) {
        this.db = db;
        this.transaction = TransactionalOperator.create(manager);
        this.stream = stream;
    }

    // saveForEvent의 트랜잭션에 참여합니다. 발행에 필요한 값만 보관합니다.
    Mono<ReserveResponseDto> enqueue(ReserveResponseDto request) {
        return db.sql("INSERT INTO reserve_request_outbox (reserve_id, item_id, quantity) VALUES (:id, :item, :qty)")
                .bind("id", request.getReserveId()).bind("item", request.getReserveItemId())
                .bind("qty", request.getReserveQty()).fetch().rowsUpdated().thenReturn(request);
    }

    private record InventoryRequest(String reserveId, Long reserveItemId, Integer reserveQty) {}

    @Scheduled(fixedDelay = 500, initialDelayString = "${reservation.outbox.delay:0}")
    void dispatch() {
        // 한 번에 한 행만 잠급니다. 발행 뒤 커밋 전에 중단되면 같은 예약 ID로 재전달됩니다.
        for (int i = 0; i < 32; i++) {
            Mono<Long> next = db.sql("""
                    SELECT reserve_id, item_id, quantity FROM reserve_request_outbox
                    ORDER BY sequence_id LIMIT 1 FOR UPDATE SKIP LOCKED
                    """)
                    .map((row, meta) -> new InventoryRequest(row.get("reserve_id", String.class),
                            row.get("item_id", Long.class), row.get("quantity", Integer.class)))
                    .one()
                    .flatMap(request -> Mono.fromRunnable(() -> publish(request))
                            .subscribeOn(Schedulers.boundedElastic())
                            .then(db.sql("DELETE FROM reserve_request_outbox WHERE reserve_id = :id")
                                    .bind("id", request.reserveId()).fetch().rowsUpdated()));
            if (transaction.transactional(next).block(Duration.ofSeconds(20)) == null) {
                return;
            }
        }
    }

    private void publish(InventoryRequest request) {
        CorrelationData confirmation = new CorrelationData();
        var message = MessageBuilder.withPayload(request)
                .setHeader(AmqpHeaders.PUBLISH_CONFIRM_CORRELATION, confirmation).build();
        if (!stream.send("reserveRequest-out-0", message)
                || !confirmation.getFuture().orTimeout(10, TimeUnit.SECONDS).join().isAck()
                || confirmation.getReturned() != null) {
            throw new IllegalStateException("재고 변경 신청을 전달하지 못했습니다.");
        }
    }
}
