import java.nio.charset.StandardCharsets;
import java.util.concurrent.TimeoutException;
import java.util.concurrent.atomic.AtomicBoolean;

import com.rabbitmq.client.ConnectionFactory;
import com.rabbitmq.client.MessageProperties;

/** Publish directly to every portal queue with no reconnect or transparent retry. */
public class QuorumProbe {
    public static void main(String[] args) throws Exception {
        boolean quorum = Boolean.parseBoolean(args[0]);
        var factory = new ConnectionFactory();
        factory.setHost("127.0.0.1");
        factory.setPort(Integer.parseInt(System.getenv("SPRING_RABBITMQ_PORT")));
        factory.setUsername(System.getenv("SPRING_RABBITMQ_USERNAME"));
        factory.setPassword(System.getenv("SPRING_RABBITMQ_PASSWORD"));
        factory.setAutomaticRecoveryEnabled(false);
        factory.setConnectionTimeout(5000);
        factory.setHandshakeTimeout(10000);
        factory.setChannelRpcTimeout(10000);
        var connection = factory.newConnection();
        try {
            var control = connection.createChannel();
            var channel = connection.createChannel();
            channel.confirmSelect();
            var acked = new AtomicBoolean();
            var rejected = new AtomicBoolean();
            channel.addConfirmListener((tag, multiple) -> acked.set(true), (tag, multiple) -> rejected.set(true));
            var returned = new AtomicBoolean();
            channel.addReturnListener(message -> returned.set(true));
            for (int i = 2; i < args.length; i++) {
                byte[] body = (args[1] + ":" + args[i]).getBytes(StandardCharsets.UTF_8);
                channel.basicPublish("", args[i], true, MessageProperties.PERSISTENT_TEXT_PLAIN, body);
            }
            try {
                if (channel.waitForConfirms(quorum ? 15000 : 5000) != quorum) {
                    throw new IllegalStateException("Unexpected publisher confirmation: " + args[1]);
                }
            } catch (TimeoutException deadline) {
                // A missing confirm is indeterminate, not proof that a message was discarded.
                if (quorum) throw deadline;
            }
            // The publishing channel can stall behind a quorum write. Check the same TCP connection independently.
            control.exchangeDeclarePassive("amq.topic");
            if (!channel.isOpen() || returned.get() || (quorum ? rejected.get() : acked.get())) {
                throw new IllegalStateException("Unexpected routing, confirmation or disconnect: " + args[1]);
            }
        } finally {
            connection.abort(3000);
        }
    }
}
