import java.util.List;
import java.util.Map;
import java.util.concurrent.atomic.AtomicBoolean;

import com.rabbitmq.client.Channel;
import com.rabbitmq.client.ConnectionFactory;

/** Re-drive the two failed deliveries in the disposable portal, never a live queue. */
public class ReplayReservations {
    public static void main(String[] args) throws Exception {
        var factory = new ConnectionFactory();
        factory.setHost("127.0.0.1");
        factory.setPort(Integer.parseInt(System.getenv("SPRING_RABBITMQ_PORT")));
        factory.setUsername(System.getenv("SPRING_RABBITMQ_USERNAME"));
        factory.setPassword(System.getenv("SPRING_RABBITMQ_PASSWORD"));
        factory.setAutomaticRecoveryEnabled(false);
        try (var connection = factory.newConnection(); var channel = connection.createChannel()) {
            channel.confirmSelect();
            var returned = new AtomicBoolean();
            channel.addReturnListener(message -> returned.set(true));
            for (String queue : List.of("inventory-updated.topic.reserved", "reserve-request.topic.reserved")) {
                replay(channel, queue, returned);
            }
        }
    }

    private static void replay(Channel channel, String queue, AtomicBoolean returned) throws Exception {
        String source = queue + ".dlq";
        var delivery = channel.basicGet(source, false);
        if (delivery == null || delivery.getMessageCount() != 0) {
            throw new IllegalStateException("Expected exactly one dead letter in " + source);
        }
        var properties = delivery.getProps();
        if (!(properties.getHeaders().get("x-death") instanceof List<?> deaths) || deaths.isEmpty()
                || !(deaths.get(0) instanceof Map<?, ?> death)
                || !queue.equals(String.valueOf(death.get("queue")))
                || !"rejected".equals(String.valueOf(death.get("reason")))) {
            throw new IllegalStateException("Unexpected dead-letter origin for " + source);
        }
        // Send directly to the original queue. A rejected or unroutable publish must leave the DLQ intact.
        channel.basicPublish("", queue, true, properties, delivery.getBody());
        channel.waitForConfirmsOrDie(10000);
        if (returned.get()) {
            throw new IllegalStateException("Unroutable replay to " + queue);
        }
        channel.basicAck(delivery.getEnvelope().getDeliveryTag(), false);
        if (channel.messageCount(source) != 0) {
            throw new IllegalStateException("Dead letter still present in " + source);
        }
    }
}
