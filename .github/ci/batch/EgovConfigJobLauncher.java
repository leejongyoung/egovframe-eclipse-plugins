package egovframework.example.bat.config;

import javax.sql.DataSource;

import egovframework.example.bat.jdbc.EgovBatchDbType;
import org.egovframe.rte.bat.core.launch.support.EgovBatchRunner;
import org.springframework.batch.core.configuration.JobRegistry;
import org.springframework.batch.core.configuration.support.MapJobRegistry;
import org.springframework.batch.core.configuration.support.ScopeConfiguration;
import org.springframework.batch.core.launch.JobOperator;
import org.springframework.batch.core.launch.support.JobOperatorFactoryBean;
import org.springframework.batch.core.repository.JobRepository;
import org.springframework.batch.core.repository.support.JdbcJobRepositoryFactoryBean;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.context.annotation.Import;
import org.springframework.transaction.PlatformTransactionManager;

@Configuration
@Import(ScopeConfiguration.class)
public class EgovConfigJobLauncher {

    @Bean
    public EgovBatchRunner batchRunner(JobOperator operator, JobRepository repository) {
        // In Batch 6 the repository also exposes the JobExplorer read operations.
        return new EgovBatchRunner(operator, repository, repository);
    }

    @Bean
    public JdbcJobRepositoryFactoryBean jobRepository(DataSource dataSource,
            PlatformTransactionManager transactionManager, @Value("${Globals.DbType}") String dbType) {
        JdbcJobRepositoryFactoryBean factory = new JdbcJobRepositoryFactoryBean();
        factory.setDataSource(dataSource);
        factory.setTransactionManager(transactionManager);
        factory.setDatabaseType(EgovBatchDbType.databaseType(dbType));
        factory.setIncrementerFactory(EgovBatchDbType.incrementerFactory(dataSource, dbType));
        factory.setIsolationLevelForCreate(EgovBatchDbType.isolationLevelForCreate(dbType));
        return factory;
    }

    @Bean
    public JobOperatorFactoryBean jobOperator(JobRegistry registry, JobRepository repository,
            PlatformTransactionManager transactionManager) {
        JobOperatorFactoryBean factory = new JobOperatorFactoryBean();
        factory.setJobRegistry(registry);
        factory.setJobRepository(repository);
        factory.setTransactionManager(transactionManager);
        return factory;
    }

    @Bean
    public MapJobRegistry jobRegistry() {
        return new MapJobRegistry();
    }
}
